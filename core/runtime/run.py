# core/runtime/run.py — the loop, and the six things it is made of

"""One loop object, whose constructor is data.

:class:`~core.runtime.mission.MissionRunner` grew thirty parameters, and a
thirty-parameter constructor is not a wide seam — it is a missing one.  The
parameters are not thirty independent facts: they are six cohesive ones,
each with a class of decision behind it, and the day the staged path wanted
the same behaviour it copied ten of the thirty and hand-listed six of
``grounding``'s ten fields.  That is what a constructor with no shape costs,
and it is the whole argument for this module.

So :class:`Run` takes **six objects and nothing else**, and each one is the
one owner of a class of fact:

* :class:`Personality` — what the model is told and what it is held to: the
  system message, the seeded turns, the grounding validator, the critic;
* :class:`ToolPlane` — the only way out, and who may say yes to it: the
  bus, the closed set, the gated names, the store tool;
* :class:`Bounds` — everything that can stop a run: the wall clock, the
  cancellation, the control channel, an operator's step ceiling, and the
  supervisor that watches for a run going nowhere;
* :class:`Store` — what survives the process: the durable run log, the
  recorder, the approval store, a decision somebody already made;
* :class:`Observer` — every record out, and therefore the one place
  redaction happens and the one place the durable log is written;
* :class:`Model` — the client, the protocol and the side channels: what to
  ask, how to read the reply, what the call cost.

Six, and not five or eight, because six is how many owners there are.
``audit_ref``, ``sandbox`` and ``profile`` are **properties** of
:class:`ToolPlane` and not fields of anything: :mod:`core.runtime.mission`
already argues at length that a second resolver of "where the audit log is"
is worse than none, and this module reads all three through the functions
that argument produced.  Six objects is the count; six *owners* is the
point.

**Nothing here is new behaviour.**  The loop below is
:class:`MissionRunner`'s loop, moved: the same records in the same order
with the same bytes, down to the whitespace of a system turn, which a
served endpoint's prefix cache is keyed on.  ``MissionRunner`` is now the
**adapter** — its thirty parameters build these six objects and every
behaviour is delegated here — so a caller that has one keeps it, its
conformance suite (``tests/test_mission.py``) keeps testing the loop
through it, and ``tests/test_run_corpus.py`` replays four recorded runs
through this code and compares them to the recording record for record.

**The loop is a coroutine, and the method a caller already had is a
wrapper round it.**  :meth:`Run.arun` *is* the loop; :meth:`Run.run` runs
that coroutine to completion and does nothing else, which is what
``judais``, ``MissionRunner`` and the staged path call and why none of
them had to change.  Every ``await`` in it is at a point the loop already
chose to stop at — before and after a model call, around a dispatch, at a
gate's wait, between the frames of a streamed answer — so the *order* of
what a mission does is the order it always did, and the records are the
same records: the guard for that claim is ``tests/test_run_corpus.py``,
which replays four recorded runs through this code and compares them
field for field, and reports no drift in the prompts either.

What being a coroutine buys is that the waiting stops being a blocked
thread.  A model call goes out through :func:`asyncio.to_thread`, so a
59 tok/s endpoint no longer holds the loop while it writes; a dispatch
does too; a gate awaits the control channel instead of sleeping on it.
None of that is visible on the wire, and all of it is what makes
``asyncio.gather`` over :meth:`Run.child` possible — which is the
capability this was done for, and which is the parallel-children lane's
to spend (``ROADMAP.md`` §2.6.2).

The import runs one way at module level: this module reads the vocabulary —
the transcript shapes, the protocol text, the record builders, the bus
readers — out of :mod:`core.runtime.mission`, and that module reaches for
:class:`Run` inside ``MissionRunner.__init__``, which is a runtime import
for exactly that reason and the only place the arrow points back.

:class:`Run` is not :class:`core.durable.Run`, which is a row in a run
store.  The two do not meet: nothing here imports that one, and
:class:`Store` holds the :class:`~core.durable.RunStore` it comes out of.
"""

from __future__ import annotations

import asyncio
import sys
import hashlib
import itertools
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from typing import (
    Any, Callable, Dict, FrozenSet, Iterator, List, Mapping, Optional, Sequence, Tuple,
)

from core.bounding import MAX_RESULT_BYTES, bound_result
from core.budgets import BudgetExhausted, Deadline, cancelled
from core.durable import RunStore
from core.redact import scrub_record
from core.runtime.answer_stream import adrain as adrain_answer
from core.runtime.approvals import ApprovalStore, ApprovalTicket
from core.runtime.backends import state as model_state
from core.runtime.backends.base import SideChannels, capturing, truncation_of
from core.runtime.context_window import (
    Compaction, MissionWindow, default_compaction_note,
)
from core.runtime.contract import SCHEMA_VERSION
from core.runtime.completion import AnswerContinuation, answer_fragment
from core.runtime.control import (
    CANCEL_STEP, GATE_DECISION, GATE_WAIT_S, INJECT,
)
from core.runtime.grounding import GroundingReport, GroundingValidator
from core.runtime.mission import (
    ANSWER_FUNCTION, ANSWER_TOOL, AWAITING_APPROVAL, CANCEL_STEP_LATE,
    CANCEL_STEP_NOTE, CANCELLED, JSON_PROTOCOL, NATIVE_PROTOCOL,
    NATIVE_PROTOCOL_TEXT, PLANE_CHANGED, PROTOCOL, PROTOCOLS, MissionCall,
    MissionStep, MissionTranscript, _finished_record,
    _grounding_record, _profile_field, _protocol_field, _record_decision,
    _run_field, _takes_deadline, _takes_step, audit_ref_of, first_json_object,
    persist_record, sandbox_of, second_opinion, stacked, strip_envelope,
    validate_history,
)
from core.runtime.mission_stream import (
    ANSWER, ANSWER_DELTA, GATE_REQUESTED, GROUNDING, MISSION_FINISHED,
    MISSION_STARTED, MODEL_STATE, REPLY_REJECTED, STEP_STARTED, TOOL_CALL,
    TOOL_RESULT,
)
from core.runtime.mission_stream import Observer as Sink
from core.runtime.messages import assistant_turn
from core.runtime.prompts import DEFERRED_GOVERNED_PLANE, GOVERNED_PLANE
from core.runtime.results import (
    BRANCH_ARGUMENT, RESULT_TOOL, BranchedStores, MissionResultStore,
)
from core.runtime.schema_check import check as check_arguments
from core.runtime.schema_check import empty_envelope
from core.runtime.supervisor import (
    NUDGE, NUDGE_NOTE, STUCK, Supervisor, WIND_UP,
)
from core.runtime.usage import Ledger, Rate, RequestContext
from core.runtime.task_state import TASK_TOOL, TaskContext
from core.tools.descriptors import same_tool, summarize_input_schema

__all__ = ["Bounds", "Model", "NO_SUPERVISOR", "Observer", "Personality",
           "Run", "Store", "ToolPlane"]


# ── what the model is told, and what it is held to ──────────────────────────


@dataclass(frozen=True)
class Personality:
    """The voice a run speaks in and the grammar it is checked against.

    Frozen, because none of it changes inside a run: a mission that
    re-wrote its own persona mid-loop would move the bytes under a served
    endpoint's prefix cache on a step nobody could point at.  What *does*
    change under a run is the catalogue, and that is :class:`ToolPlane`'s.

    ``history`` is validated **here**, at construction, by
    :func:`~core.runtime.mission.validate_history` — the one answer to "is
    this a conversation history this loop will seed", shared with the CLI —
    and what is kept is the cleaned list that function returns.  A refusal
    is loud for the reason it is loud there: a malformed history silently
    dropped reproduces the exact failure the feature exists to fix.
    """

    #: Persona and skill prompt, already joined by the caller.
    system_message: str = ""
    #: The conduct section — how to work a governed tool plane — stacked
    #: between the catalogue and core memory by :meth:`Run.system_turn`.
    #:
    #: Three states, and the third is the only reason this is a field at
    #: all.  ``None``, the default, is the framework's own
    #: :data:`~core.runtime.prompts.GOVERNED_PLANE`: it is what a
    #: deployment would otherwise write for itself, so it is not a thing a
    #: caller should have to ask for.  ``""`` **suppresses** the section —
    #: *a platform that has its own conduct text sets this empty and writes
    #: it in the persona*, which is the one case a knob was owed, because
    #: two paragraphs saying the same thing in different words is the
    #: second emitter this repository keeps paying for.  Any other string
    #: replaces it, for the platform that wants the position without the
    #: prose.
    #:
    #: It is NOT the persona's: the persona is what this deployment is, and
    #: this is what every deployment of this framework is.  A platform that
    #: pasted it into ``system_message`` would get the same bytes in a
    #: different order the day the framework's text changed.
    conduct: Optional[str] = None
    #: Prior turns, oldest first, seeded between the system turn and the
    #: objective.  ``()`` is a mission that starts cold.
    history: Sequence[Mapping[str, str]] = ()
    #: A :class:`~core.runtime.grounding.GroundingValidator`, or ``None``
    #: for a mission nobody configured a grammar for.
    grounding: Optional[GroundingValidator] = None
    #: Optional task-scoped reading/exposure within the plane's fixed ceiling.
    deferred_skills: Any = field(default=None, kw_only=True)
    #: A :class:`~core.critic.mission.MissionCritic`, or ``None``.
    #: Duck-typed rather than imported: a mission not using a critic must
    #: not pay for pydantic and a transport.
    critic: Any = None
    #: What the platform is called to ``import``, for the one planner rung
    #: that writes code against an SDK.  ``""`` withholds that rung.  The
    #: staged path is its only reader; it is here because it is a fact
    #: about what the model is told, which is what this object owns.
    sdk_import: str = ""
    #: A :class:`~core.memory.bank.MemoryBank`, or ``None`` for a run with
    #: no memory at all — which is every run until a deployment sets
    #: ``JUDAIS_LOBI_MEMORY`` or a library caller passes one.
    #:
    #: It is a field of THIS object and not of :class:`ToolPlane`, though
    #: it puts two tools on the plane, because what a bank is *for* is what
    #: the model is told: a pinned core block at the top of every system
    #: turn, a titles-only hint beside the objective, and a policy sentence
    #: saying that a recalled fact is dated.  The tools are how the model
    #: acts on that, and they are registered for the length of the run the
    #: way the result store is — see :meth:`Run._register_memory`.
    #:
    #: Duck-typed rather than imported, exactly as :attr:`critic` is: a
    #: mission with no bank must not pay for SQLite, numpy and an embedding
    #: client at import time.  What this loop asks of it is four methods —
    #: ``core()``, ``hint()``, ``reflect()``, ``tool_names()`` — plus
    #: ``register_on()``.
    #:
    #: ``None`` is byte-for-byte the harness that existed before memory
    #: did: :meth:`Run.system_turn` stacks ``""`` and
    #: :func:`~core.runtime.mission.stacked` drops it, and
    #: :meth:`Run.seed`'s objective turn is the objective and nothing else.
    #: ``tests/test_run_corpus.py`` is what says so.
    memory: Any = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "history", validate_history(self.history))


# ── the only way out, and who may say yes to it ─────────────────────────────


@dataclass(frozen=True)
class ToolPlane:
    """The bus, the closed set, and the three facts read off the bus.

    Frozen, and :attr:`offered` is nonetheless a **live list**: what is
    offered changes under a running mission — a server registers a tool and
    notifies, the bridge picks it up — and :meth:`Run._relearn_the_plane`
    edits that list in place.  The membership moves; the object does not,
    which is what lets a child run share one plane with its parent.

    ``sandbox``, ``audit_ref`` and ``profile`` are **properties and never
    fields**.  Each is read off the bus through the function in
    :mod:`core.runtime.mission` that is already its one owner, and that
    module says at length why: a second resolver of "where the audit log
    is" is worse than none, because the day the two disagree the stream
    names a file nothing wrote to and a consumer believes it.
    """

    #: A :class:`~core.tools.bus.ToolBus`.  The only way out of here.
    bus: Any
    #: The mission's closed set — which registered tools this run may name.
    #: A subset, not the whole bus.  Live: see the class docstring.
    offered: Sequence[str] = ()
    #: Name to register the per-mission result store under, or ``""`` to
    #: run without one.
    store_tool: str = RESULT_TOOL
    #: Tool names that are offered and not dispatched.
    gated: FrozenSet[str] = frozenset()
    #: The function declarations a native request carries, when the caller
    #: builds them.  Written by the caller that owns the request; this loop
    #: never sends one.  Empty on every JSON-protocol run.
    schemas: Sequence[Mapping[str, Any]] = ()
    #: ``admits(grew, offered) -> names that may join``.  The runner asks;
    #: it never decides.  ``None`` admits whatever the bus grew.
    admits: Optional[Callable[[Sequence[str], Sequence[str]],
                              Sequence[str]]] = None
    #: Told when :attr:`offered` changes, with the new whole list.
    plane_changed: Optional[Callable[[List[str]], None]] = None
    #: Which child of the mission this plane is leased to, or ``""`` for the
    #: mission itself.  Set by :meth:`lease` and by nothing else; it is the
    #: key this plane's run publishes its result store under and the word
    #: that rides the store dispatch.  It is **not** ``Observer.name``: that
    #: names the records, this names the store, and they are the same string
    #: because they are the same child — :meth:`Run.child` sets both from
    #: one argument.
    store_branch: str = ""
    #: The stores of every child leasing this plane, behind one registered
    #: tool.  Shared by identity with every lease, which is the whole of how
    #: two children avoid colliding on ``mission_result``; created here when
    #: a caller does not hand one in, so an ordinary plane is an ordinary
    #: plane and :func:`~dataclasses.replace` — the ticket's widening,
    #: :meth:`narrow`, :meth:`lease` — carries the same one through.
    stores: Any = None
    #: The scopes an operator pre-authorised for this run beyond its
    #: profile, sorted, or ``()`` for the ordinary run nobody widened.  Set
    #: by :meth:`grant` and by nothing else; it is what the opening frame
    #: says as ``granted`` and what the console announces, and the *effect*
    #: of it lives on the bus's capability engine, which is the one object
    #: every dispatch consults.
    granted: Tuple[str, ...] = ()

    def __post_init__(self) -> None:
        # A list of this object's own: a caller's sequence is data it still
        # holds, and the plane edits its membership in place.
        object.__setattr__(self, "offered",
                           [str(name) for name in self.offered])
        object.__setattr__(self, "store_tool",
                           (self.store_tool or "").strip())
        object.__setattr__(self, "gated",
                           frozenset(str(name) for name in self.gated if name))
        object.__setattr__(self, "store_branch",
                           str(self.store_branch or "").strip())
        object.__setattr__(self, "granted",
                           tuple(sorted({str(scope) for scope in self.granted
                                         if str(scope).strip()})))
        if self.stores is None:
            object.__setattr__(self, "stores", BranchedStores())

    # ── the three facts that are read off the bus and never stored ──────

    @property
    def sandbox(self) -> str:
        """``"bwrap"`` or ``"none"`` — through
        :func:`~core.runtime.mission.sandbox_of`, which is its one owner."""
        return sandbox_of(self.bus)

    @property
    def audit_ref(self) -> Optional[str]:
        """The audit file this plane's dispatches are written to, or
        ``None`` — through :func:`~core.runtime.mission.audit_ref_of`."""
        return audit_ref_of(self.bus)

    @property
    def profile_field(self) -> Dict[str, Any]:
        """``{"profile": name}`` or ``{}`` — the opening frame's OPTIONAL
        field, in the shape the record wants it, through
        :func:`~core.runtime.mission._profile_field`.

        The dict and not the name, because *when the field is present* is
        the same decision as *what it says* and one owner holds both.
        """
        return _profile_field(self.bus)

    @property
    def profile(self) -> Optional[str]:
        """The capability profile governing this plane, or ``None``.

        The same fact :attr:`profile_field` states, for a reader that wants
        the word rather than the field — off the same owner, so the two can
        never disagree about whether there is one.
        """
        return self.profile_field.get("profile")

    def resync(self) -> None:
        """Ask the bus to bring its registry up to date, now, if it can.

        The difference between *what the bus has been told* and *what the
        server has*.  A bridge re-lists on its own thread when a server
        notifies it, so :meth:`registered` answers with whatever had landed
        by the time it was asked — which is a race whenever the answer
        decides what the model is about to be shown.  This is the pull side
        of that: :meth:`core.tools.bus.ToolBus.resync` asks every source
        behind the registry to catch up, bounded by the source and never by
        this loop.

        ``getattr`` for the reason :meth:`registered` uses one: a caller
        may hand a run any object with ``dispatch`` and ``describe_tool``,
        and a bus that cannot be resynced is a bus whose registry is
        already whatever it is going to be.
        """
        pull = getattr(self.bus, "resync", None)
        if pull is None:
            return
        try:
            pull()
        except Exception:                       # pragma: no cover - defensive
            # A refresh that failed is a plane one re-list behind, which is
            # what every run had before this existed. Not a mission ending.
            pass

    @property
    def granted_field(self) -> Dict[str, Any]:
        """``{"granted": [...]}`` or ``{}`` — the opening frame's OPTIONAL
        field, in the shape the record wants it.

        A dict and not the list, for the reason :attr:`profile_field` is
        one: *whether the field is present* is the same decision as *what it
        says*, and one owner holds both.  Empty on every run nobody widened,
        which is nearly every run — so a consumer that has never heard of
        ``granted`` reads the stream it always read, and one that has can
        answer "what may this run do" off the opening frame instead of
        inferring it from a profile name that is no longer the whole truth.
        """
        return {"granted": list(self.granted)} if self.granted else {}

    def registered(self) -> Optional[List[str]]:
        """What the bus has registered, or ``None`` when it cannot say.

        ``getattr`` for the reason :func:`~core.runtime.mission.audit_ref_of`
        uses one: a caller may hand a run any object with ``dispatch`` and
        ``describe_tool``, and a fake bus in somebody's test suite is not
        obliged to know how to list itself.  A bus that cannot answer is a
        run whose offered set never changes, which is what every run did
        before this existed.
        """
        lister = getattr(self.bus, "list_tools", None)
        if lister is None:
            return None
        try:
            return [str(name) for name in lister()]
        except Exception:                       # pragma: no cover - defensive
            return None

    def takes_deadline(self) -> bool:
        """Whether this bus's ``dispatch`` accepts a ``deadline_s`` ceiling.

        Through :func:`~core.runtime.mission._takes_deadline`, which asks
        the signature and explains why a mission may not simply pass a
        timeout down.  Asked once per run and not per dispatch.
        """
        return _takes_deadline(self.bus)

    def takes_step(self) -> bool:
        """Whether this bus's ``dispatch`` accepts the audit's ``step``.

        Through :func:`~core.runtime.mission._takes_step`, the same probe
        of the same signature, and asked once per run for the same reason.
        """
        return _takes_step(self.bus)

    def lease(self, branch: str = "") -> "ToolPlane":
        """A plane for one child run, whose result store does not collide.

        The same plane in every respect a mission can see — the same bus,
        the same live :attr:`offered` list, the same gated set, the same
        schemas, the same ``admits`` and the same ``plane_changed``, all by
        identity — with one thing changed: :attr:`store_branch`, which is
        the key this child's :class:`~core.runtime.results.MissionResultStore`
        is published under in the :attr:`stores` registry the lease shares
        with its parent.

        **The model is told the same tool name on every branch**, and that
        is the decision this method is.  Two children on one bus used to
        collide outright:
        :meth:`~core.runtime.results.MissionResultStore.register_on` refuses
        a name that is taken, which is what stopped a staged turn from
        running two steps at once.  The other way out was a namespaced tool
        per child — ``mission_result@s1`` — and it is wrong twice over.  The
        name is in the protocol text the child is given, so two children
        would open with two different prompts for one job, and a served
        endpoint's prefix cache is keyed on those bytes; and a sibling's
        descriptor sitting on the bus is a name
        :meth:`Run._relearn_the_plane` reads as a tool the bus *grew* —
        with no ``admits`` to say otherwise, one child would be offered the
        other child's store.

        So there is one descriptor and it routes: see
        :class:`~core.runtime.results.BranchedStores`.  What a child adds to
        its own store dispatch is the branch it is, which the loop puts on
        the call after the schema check and only for the mission's own tool.

        A lease of a plane with no store tool is a plane with no store tool;
        the branch is still recorded, because it costs nothing and a caller
        that later gives the plane a store gets the right one.
        """
        leased = replace(self, store_branch=str(branch or ""))
        # The offered list back by IDENTITY. `__post_init__` gives every
        # plane a list of its own — right for a caller's sequence, and right
        # for `narrow`, which is a different plane — and wrong here: what is
        # offered changes under a running turn, `_relearn_the_plane` edits
        # the membership in place, and a lease with a copy would be a child
        # that never hears about a tool the bus grew. One plane, one answer
        # to "what may be called now", is the whole reason a child shares it.
        object.__setattr__(leased, "offered", self.offered)
        return leased

    # ── the result store, opened per branch and registered once ─────────

    def open_store(self, results: Any) -> str:
        """Publish *results* as this branch's, registering the tool once.

        Returns the registered name, or ``""`` when this plane runs without
        a store — the flag :meth:`Run.arun` already held, unchanged.
        """
        if not self.store_tool:
            return ""
        return self.stores.open(self.bus, self.store_tool,
                                self.store_branch, results)

    def close_store(self) -> None:
        """Drop this branch's store; withdraw the tool with the last one."""
        if self.store_tool:
            self.stores.close(self.bus, self.store_branch)

    def store_routing(self, name: str) -> Dict[str, Any]:
        """``{"branch": …}`` when *name* is this plane's store tool, else ``{}``.

        The dict and not the word, in the shape the dispatch wants it, for
        the reason :attr:`profile_field` is a dict: *whether* the keyword
        rides is the same decision as *what it says*, and one owner holds
        both.  Empty for an unbranched run, so a mission with no children
        dispatches exactly the call it always dispatched.
        """
        if not (self.store_branch and name and name == self.store_tool):
            return {}
        return {BRANCH_ARGUMENT: self.store_branch}

    def narrow(self, scopes: Sequence[str]) -> "ToolPlane":
        """This plane restricted to *scopes*, for a role that may do less.

        This is what ``CapabilityEngine.set_scope_constraints`` becomes now
        that governance has **one** surface instead of two.  The mission
        path narrows a plane already — a closed set plus per-tool profiles
        decides which registered tools a run may name — and the kernel path
        narrowed a *scope* allowlist on the bus's capability engine through
        a second method that only the orchestrator ever called.  Both are a
        plane admitting less than its bus can do, and after this both are
        one object's :meth:`narrow`.

        The constraint is applied to the bus's own
        :class:`~core.tools.capability.CapabilityEngine`, read off the bus
        through ``getattr`` exactly as
        :func:`~core.runtime.mission.audit_ref_of` reads the audit
        reference: a caller may hand a run any object with ``dispatch`` and
        ``describe_tool``, and a fake bus in a test suite owes no capability
        engine.  A bus with no engine to constrain is one whose dispatch was
        never scope-gated, and narrowing it is a no-op rather than a
        failure — the honest reading of "restrict what is already
        unrestricted".

        Returned, not mutated in place: the plane the orchestrator hands its
        roles is the value this returns, and the plane it started with is
        left as it was — a frozen object copied through
        :func:`~dataclasses.replace`, so a caller still holding the wider
        plane still holds the wider plane.  The *effect* — which scopes the
        engine now allows — lives on the shared engine, because that is the
        one object every dispatch consults; an allowlist that lived anywhere
        else would be a constraint the dispatch never read.  The
        orchestrator re-narrows at each phase boundary, so the engine's
        allowlist is this phase's and not the last one's, exactly as
        ``set_scope_constraints`` was called once per phase before it.
        """
        engine = getattr(self.bus, "capability_engine", None)
        if engine is not None and hasattr(engine, "set_scope_constraints"):
            engine.set_scope_constraints([str(scope) for scope in scopes])
        return replace(self)

    def grant(self, scopes: Sequence[str]) -> "ToolPlane":
        """This plane pre-authorised for *scopes*, for a run allowed more.

        :meth:`narrow`'s opposite and its neighbour on purpose: one plane
        object owns both directions of "what may this run ask for", so an
        operator's widening and a step's least privilege are read in one
        place rather than in a flag handler and an orchestrator.  ``narrow``
        constrains, ``grant`` widens, and both return a new plane rather
        than mutating this one.

        **What it is.**  February named three ways a capability is granted:
        the interactive prompt (this repo's ``--gate-tool``/``--gate-wait``
        seam), a policy file, and *session-scoped pre-authorisation* — an
        operator saying at the door, once, that this run may do a thing its
        profile does not carry.  This is the third, and the flag is
        ``--grant``.

        **The ceiling.**  A grant may name any scope
        :func:`~core.policy.profiles.known_scopes` knows, including scopes
        above the run's profile — withholding those would make the flag a
        no-op.  It may not name ``*``: that is ``--profile god``, and it
        should stay the loud decision it already is.  Three things it does
        **not** widen, because they are not scopes:

        * the **sandbox** — ``python.exec`` granted to a run whose manifest
          says ``sandbox: bwrap`` still executes under bwrap; a grant says
          what may be asked for, never how it is isolated;
        * the **gated set** — a tool behind ``--gate-tool`` still stops for
          an approval, which is a decision about one call rather than about
          a capability;
        * the **closed set** — a scope is not a tool, and a name the skill
          manifest never offered stays unofferable.

        The refusal of a scope this grant covers is worded differently for
        the same reason (see
        :func:`~core.policy.profiles.denial_reason`): if a granted scope is
        still denied, something *narrower* said no, and naming the profile
        would send an operator to raise a ceiling they have already cleared.

        A bus with no capability engine is a bus whose dispatch was never
        scope-gated, and granting on it is a no-op rather than a failure —
        the same reading :meth:`narrow` gives, for the same reason.  The
        plane still records what was asked for, so the opening frame says
        what an operator typed even where nothing enforced it.

        **Checked here, and here is the one owner of the check.**  The two
        refusals above — no ``*``, no scope no profile names — were written
        into :func:`~core.policy.profiles.parse_grants`, which is the CLI's
        door, and this method took whatever it was handed.  So a library
        caller (and this repo's own :class:`~core.runtime.swarm.SwarmRunner`
        is one) could ``grant(["*"])`` or ``grant(["shel.exec"])``, have the
        engine grant a scope no tool has ever required, and have the name
        advertised on ``mission_started.granted`` — a run announcing a
        capability it does not have, which is how somebody comes to believe
        a mission may do something it may not.  The check belongs on the
        object that performs the widening; the CLI door still refuses first,
        so an operator's typo is still answered before a server is dialled
        and with the whole known set listed.
        """
        wanted = [str(scope).strip() for scope in scopes if str(scope).strip()]
        if not wanted:
            return self
        # Imported here rather than at module scope, like `known_scopes`'s
        # other caller: this module is the loop and the policy table is the
        # policy package's.
        from core.policy.profiles import WILDCARD, known_scopes

        known = known_scopes()
        unknown = [scope for scope in wanted if scope not in known]
        if unknown:
            raise ValueError(
                "grant: no such scope "
                + ", ".join(repr(scope) for scope in unknown)
                + (" — '*' is not a grant; that is the god profile"
                   if WILDCARD in unknown else "")
                + ". Known scopes: " + ", ".join(known))
        engine = getattr(self.bus, "capability_engine", None)
        if engine is not None and hasattr(engine, "grant_scopes"):
            engine.grant_scopes(wanted)
        return replace(self, granted=tuple(self.granted) + tuple(wanted))


# ── everything that can stop a run ──────────────────────────────────────────


#: What :attr:`Bounds.supervisor` is set to for a run that is to have
#: **no** supervisor.
#:
#: A sentinel and not ``None`` because ``None`` now means "the default one"
#: — and the two have to be distinguishable, or the safe default could only
#: be had by making the unsafe one unreachable.  Spelled as a word rather
#: than as ``False`` so that the thing it says is legible at the call site:
#: ``Bounds(supervisor=NO_SUPERVISOR)`` is a run that will repeat itself
#: forever if the model does, and nothing but a clock, a person or an
#: operator's ``max_steps`` will end it.
#:
#: :class:`Run` normalises it back to ``None`` on its own ``bounds``, so
#: every reader downstream still asks ``if self.bounds.supervisor is None``
#: and no second spelling of "unwatched" reaches the loop.
NO_SUPERVISOR = "no_supervisor"

#: How much of the input window the system turn and tool schemas may take once
#: skills are loaded. The rest is for the conversation and the tool results.
SKILL_WINDOW_SHARE = 0.5


@dataclass(frozen=True)
class Bounds:
    """Every number and switch that can end a run, in one object.

    **No budget is set by default.**  The framework imposes none of its
    own: ``max_steps`` is ``0`` — no ceiling — and ``deadline`` is
    ``None``, because a cap of eight decided how much work a question was
    worth, which is not a decision a framework can make.  Both are things
    an operator asks for, and running out of either is a recorded outcome
    that names which one.

    **The supervisor lives here, and it is the exception to the paragraph
    above.**  It is what *replaced* the step budget: it watches for
    repetition and its ``stuck`` verdict is the one thing besides a clock
    and a person that ends a run, which is exactly what this object is a
    list of.  Putting it here also gets the sharing right for free — a
    child run inherits its parent's :class:`Bounds` unless it is handed
    others, so the swarm's sub-missions and the mission share **one**
    review budget the way they already share one :class:`~core.budgets
    .Deadline`.  Five supervisors for one turn would be five budgets, and
    a plan that loops across its steps is precisely the pattern no single
    sub-mission can see.

    And it is the one field here whose default is not *nothing*.
    ``supervisor=None`` means "the default one", built once by
    :meth:`Run.__init__` from :attr:`Model.reviewer` and shared with every
    child of the run; :data:`NO_SUPERVISOR` is how a caller asks for a run
    nothing can stop, out loud.  A watcher that only notices repetition is
    not a budget and does not decide what a question is worth — it is the
    endless-loop catch, and a bare ``Bounds()`` that switched it off was
    fail-open on the one bound this harness has.

    ``started_at`` is the instant the *mission* began, which a staged run
    hands down so a sub-mission's ``elapsed_s`` counts from triage.
    ``None`` means "this run's own start", resolved in :meth:`Run.run` —
    resolved on the run and not written back here, because this object is
    frozen and shared and the resolution belongs to whoever is running.
    """

    #: A :class:`~core.budgets.Deadline`, or ``None`` for no wall clock.
    #: Shared, and first-start-wins, so a staged mission hands one clock to
    #: triage, the planner and every sub-mission.
    deadline: Optional[Deadline] = None
    #: A :class:`~core.budgets.Cancellation`, or any object with
    #: ``is_set()``.  ``None`` is a run nobody can stop.
    cancel: Any = None
    #: A :class:`~core.runtime.control.ControlChannel` — commands coming
    #: *in*, where :class:`Observer` is records going out — or ``None``.
    control: Any = None
    #: How long a gated call waits for a decision on :attr:`control`.
    gate_wait_s: float = GATE_WAIT_S
    #: The bound on what one tool result may add to the transcript.
    max_result_bytes: int = MAX_RESULT_BYTES
    #: When the mission began, on ``time.monotonic``.  See the docstring.
    started_at: Optional[float] = None
    #: An operator's hard ceiling on model turns, or ``0`` for none.
    max_steps: int = 0
    #: A :class:`~core.runtime.supervisor.Supervisor`, ``None`` to let
    #: :class:`Run` build the default one, or :data:`NO_SUPERVISOR` for a
    #: run nothing can stop.  Duck-typed: what a run needs is ``look``,
    #: ``saw_call`` and ``saw_rejection``.
    #:
    #: ``look`` is called as ``look(objective, ledger=…, progress=…)``.
    #: ``progress`` arrived with Phase 19 (ROADMAP §2.9.6) and is the
    #: run's epistemic reading or ``None``; a watcher with no use for it
    #: takes it and drops it, and ``**_kwargs`` is the way to be sure of
    #: taking whatever comes next.  This loop passes the keyword on every
    #: step, including the steps where it is ``None``, so that a watcher's
    #: signature does not depend on whether the run has cognition on — and
    #: a watcher that does **not** take it is not a broken run: see
    #: :meth:`Run._look`, which asks the older question instead and
    #: remembers.
    #:
    #: ``None`` is not "unwatched": it made the documented example —
    #: ``Run(personality, plane, Bounds(), …)`` — a run with no
    #: endless-loop catch at all, which is fail-open on the only bound 1.0
    #: has.  See the class docstring.
    supervisor: Any = None

    def __post_init__(self) -> None:
        # Zero — or anything below it, which is a caller saying "no" in a
        # different dialect — is NO CEILING, and it is the default.
        object.__setattr__(self, "max_steps", max(0, int(self.max_steps)))
        object.__setattr__(self, "gate_wait_s",
                           max(0.0, float(self.gate_wait_s)))
        object.__setattr__(self, "max_result_bytes",
                           max(0, int(self.max_result_bytes)))

    def begin(self) -> float:
        """Start the wall clock, and answer when the run it bounds began.

        **The one owner of "a run's clock starts here".**  There were two:
        :meth:`Run.run` wound the :class:`~core.budgets.Deadline` and the
        staged path wound it again before triage, each with its own
        ``if deadline is not None``.  The two agreed only because
        :meth:`~core.budgets.Deadline.start` is first-start-wins — which
        is the property that makes one caller safe and is not an argument
        for two.

        The instant that comes back is ``started_at`` when a parent handed
        one down and *now* when nobody did, so a sub-mission's
        ``elapsed_s`` counts from the turn's triage rather than from its
        own first step.  Returned rather than written back: this object is
        frozen and shared, and whoever is running is the one that resolves
        it.
        """
        if self.deadline is not None:
            self.deadline.start()
        return time.monotonic() if self.started_at is None else self.started_at

    def stop(self) -> Optional[Tuple[str, Optional[BudgetExhausted], str]]:
        """``(outcome, budget, reason)`` when the run must stop, else ``None``.

        Returned rather than raised.  The loop wants to *end* — recorded
        outcome, intact transcript, its own ``mission_finished`` — and a
        loop that unwinds through an exception to do that is one stray
        ``except`` away from ending on somebody else's.

        Cancellation is asked about first, and that is a decision.  When a
        clock and a person both say stop at the same moment, the person is
        the one who is going to be shown a sentence about it, and
        "somebody stopped this" is the truer thing to show them than
        "it ran out of seconds" — which would also be true, and useless.
        """
        if cancelled(self.cancel):
            return self.cancelled_stop()
        exhausted = (self.deadline.exhausted()
                     if self.deadline is not None else None)
        if exhausted is not None:
            return "budget_exhausted", exhausted, ""
        return None

    @staticmethod
    def cancelled_stop() -> Tuple[str, Optional[BudgetExhausted], str]:
        """The verdict a run stopped by a person ends on.

        Its own method because there are two ways to be stopped by one and
        they must not describe it differently.  :meth:`stop` reaches it
        when the switch is found thrown at a drain point, which is how a
        ``SIGTERM``, a ``--control`` ``cancel`` and a library caller's
        :class:`~core.budgets.Cancellation` have always arrived; and
        :meth:`Run.arun` reaches it when the *task* running the loop is
        cancelled and an ``await`` raises
        :class:`asyncio.CancelledError`, which is how somebody holding the
        coroutine stops it.  Both are "a person stopped this", one word
        and one outcome — and a second spelling of it here is exactly the
        second emitter this package spent Phase 11 removing.
        """
        return "incomplete", None, CANCELLED


# ── what survives the process ───────────────────────────────────────────────


@dataclass(frozen=True)
class Store:
    """The durable half of a run: what is still there when the pipe breaks.

    One id serves the durable transcript and the approval request that
    names the run that asked, so a restart can tell a request whose run is
    gone from one whose run is still working.  ``""`` records nothing, and
    :meth:`~core.runtime.approvals.ApprovalStore.reconcile` leaves such a
    record alone rather than abandoning it.

    Named :attr:`runs` and not ``store`` because a mission's *result* store
    is a different object with a claim on that word, and two different
    things called the same word one line apart is how a caller passes the
    wrong one.  The result store is :attr:`Run.results`; this is the log.
    """

    #: A :class:`core.durable.RunStore`, or ``None`` to keep no transcript.
    runs: Optional[RunStore] = None
    #: The id of this run inside :attr:`runs`, and the id an approval
    #: request names.  ``""`` records nothing.
    run_id: str = ""
    #: A :class:`core.runtime.replay.Recorder`, or ``None``.  Duck-typed
    #: rather than imported: the recorder wraps the model and the bus at
    #: the caller's seam, and this module does not need its type to hold
    #: the fact that there is one.
    recorder: Any = None
    #: An :class:`~core.runtime.approvals.ApprovalStore`, or ``None``.
    approvals: Optional[ApprovalStore] = None
    #: An :class:`~core.runtime.approvals.ApprovalTicket` — a decision
    #: somebody already made, resolved at the door — or ``None``.
    ticket: Optional[ApprovalTicket] = None
    #: A :class:`core.runtime.cognition.ShadowCognition`, or ``None`` —
    #: ``--cognition``.  Duck-typed for :attr:`recorder`'s reason, and the
    #: reason is stronger here: the epistemic kernel is deliberately
    #: replaceable, and a loop that imported its attachment would be a loop
    #: that has to be edited to swap it.  It is durable state like the
    #: other three — one ``reasoning.jsonl`` in the same run directory,
    #: under the same ``JUDAIS_LOBI_RUNS`` — and it is **shadow**: nothing
    #: the loop does waits on it or ends differently because of it.
    #:
    #: Two things read it back, and neither of them gates.  With
    #: ``--compiled-context`` the compiled view of it rides in each step's
    #: model input (:meth:`Run._compile_context`); and where the run has
    #: goals loaded, :meth:`Run._cognitive_progress` hands the step's
    #: epistemic reading to the watcher, which may raise the same advisory
    #: review a repeated call raises — and may not end the run with it
    #: (:data:`core.runtime.supervisor.NEVER_WINDS_UP`).  "Shadow" is a
    #: claim about deciding, and it survives both: no answer is held,
    #: checked or refused against this object.
    cognition: Any = None
    #: Generic in-run task tracking, with optional caller-scoped handoff.
    task: Optional[TaskContext] = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "run_id", str(self.run_id or ""))


# ── every record out ────────────────────────────────────────────────────────


class Observer:
    """Every record a run emits, and the one place redaction happens.

    Not frozen and not a dataclass: it is a thing with behaviour, and the
    behaviour is the point.  :meth:`emit` is
    what ``MissionRunner._emit`` was — the durable log first, the
    watchers second,
    :func:`~core.redact.scrub_record` over everything, and nothing an
    observer does allowed to end a mission.

    Several sinks rather than one, because a caller already has several:
    the CLI's ``_watchers`` fans a record out to a pane, a file and a
    translator.  Zero sinks and no run store is the case that matters most
    — :meth:`emit` returns at its first line and a chat turn emits exactly
    the nothing it emits today.

    :attr:`store` is held here and not only on the :class:`Run` because
    persisting is *part of* emitting: the sink is a client of the durable
    log and not a second truth beside it, so a record a consumer saw is a
    record the transcript has.  It is the same :class:`Store` object the
    run holds, by identity.
    """

    def __init__(self, *sinks: Optional[Sink], branch: str = "",
                 store: Optional[Store] = None):
        #: The watchers, in the order they were given.  ``None`` sinks are
        #: dropped at the door so a caller may pass an optional one.
        self.sinks: Tuple[Sink, ...] = tuple(
            sink for sink in sinks if sink is not None)
        #: What a child run's records are called, and — since children can
        #: run at the same time — what every one of them carries on the
        #: wire as the OPTIONAL ``branch`` field.  ``""`` on the mission's
        #: own observer, and then no record carries the field at all: a
        #: run without children emits exactly the stream it always did.
        #: See :data:`core.runtime.contract.COMMON_OPTIONAL`.
        self.name = branch
        #: The durable log these records are written to.  See the class
        #: docstring; an empty :class:`Store` is "nothing is recorded".
        self.store = store if store is not None else Store()
        #: The next ``index`` a child's record may take in this run's ONE
        #: sequence.  Allocated by :meth:`branch`'s object **at emit time**
        #: and kept here, on the parent, because the sequence is the *run's*
        #: and not any one child's: a staged turn runs five sub-missions
        #: that each count their own steps from zero, and what a watcher
        #: must read is one mission with more steps.
        self._next_index = 0
        #: What makes the allocation above one act rather than a read and a
        #: write.  Held even though children share one event loop, where a
        #: coroutine cannot be interrupted between two statements: a
        #: :meth:`Run.run` called from a thread is a supported way in, the
        #: critic's verdict goes out through :func:`asyncio.to_thread`, and
        #: a numbering that is correct only because of where the awaits
        #: happen to be is a numbering the next refactor breaks silently.
        #: Uncontended it costs nothing, and what it buys is that two
        #: records can never take one number.
        #:
        #: It guards :attr:`_carried` too, and for a second reason: the
        #: pending ``plan`` must ride exactly one ``step_started``, and
        #: draining it in the same breath as the allocation makes that the
        #: step with the LOWEST new index — the first one on the wire —
        #: whichever child got there first.
        self._numbering = threading.Lock()
        #: Fields waiting for the next ``step_started`` **any** child emits
        #: — see :meth:`carry`.  Here rather than on a branch because the
        #: thing they are waiting for may not be the next record of the
        #: child that is running: a staged plan is announced before the
        #: first sub-mission exists, and a review of a failed gate happens
        #: between two of them.
        self._carried: Dict[str, Any] = {}
        #: The same queue, per named child: fields waiting for the next
        #: ``step_started`` **that one child** emits and no other.  Also
        #: here on the parent, because the child that will take them may
        #: not exist yet either — a campaign materialises a step's input
        #: artifacts before it builds the run that will read them.  See
        #: :meth:`carry`, which is the one door onto both dicts.
        self._carried_by: Dict[str, Dict[str, Any]] = {}

    def emit(self, event: str, **fields: Any) -> None:
        """One record to every watcher, or nothing.  Never raises.

        A mission must not fail because somebody was watching it, so an
        observer that throws is dropped rather than propagated — the
        alternative is a browser tab closing and taking an 11,000 s
        submission with it.

        **And it is the choke point for redaction.**  Every record leaves
        through here, so :func:`core.redact.scrub_record` is applied here and
        no emitter below can forget it: an exception rendered into ``error``
        or ``problem`` stops naming this host's home directory, this host, or
        a credential in this process's environment before a watcher ever sees
        it.  ``output`` and ``arguments`` are deliberately untouched — see
        :data:`core.redact.WHY_VERBATIM`, and in particular that the grounding
        validator checks an answer against the store's copy of a result, which
        a rewritten stream copy would no longer match.
        """
        if not self.sinks and self.store.runs is None:
            return
        record = scrub_record({"event": event, **fields})
        # The store first, then the watcher: the sink is a CLIENT of the
        # durable log and not a second truth beside it, so a record a
        # consumer saw is a record the transcript has. The scrubbed copy
        # goes to both — a credential that must not reach a pane must not
        # reach a file on disk either.
        persist_record(self.store.runs, self.store.run_id, record)
        if not self.sinks:
            return
        try:
            for sink in self.sinks:
                sink(record)
        except Exception:                       # pragma: no cover - defensive
            pass

    def carry(self, *, branch: str = "", **fields: Any) -> None:
        """Put *fields* on the next ``step_started`` a child of this
        observer emits.

        ``plan``, ``resumed`` and ``review`` are declared OPTIONAL on
        ``step_started`` and on no other event, so a field an event does
        not declare is a field a consumer meets with no sentence for.  Each
        of the three becomes true *between* records: a staged plan is drawn
        before the first sub-mission exists, a resumption is a fact about
        the stretch that is starting, and a review of a failed gate happens
        after one sub-mission ended and before the next begins.  So they
        wait here for the next step to ride, which is the next thing a
        watcher hears and the moment each of them starts being true.

        Waiting on the *parent* and not on a branch, because the child that
        will carry them may not exist yet — see :attr:`_carried`.  Called
        again with the same key replaces it: a plan as redrawn is the plan
        the steps arriving next belong to, not a second plan beside the one
        that was abandoned.

        **Which child takes them, when two are running.**  The one whose
        ``step_started`` gets the lowest of the new indices — the first of
        them on the wire — because the drain happens inside the same
        critical section the index is allocated in.  Exactly one step
        carries them, whatever the children do, and it is the earliest
        step of the stretch the fields are about, which is what a plan is
        a fact about.

        **Named a child, they wait for that child.**  Everything above is
        true of a fact about the *stretch* — a plan, a resumption, a review
        — where "whichever step opens first" is the right answer.  It is
        the wrong answer for a fact about ONE child: a campaign step's
        ``artifacts`` says what *that step* was handed and what it owes, and
        under a parallel wave the unkeyed queue would give both steps'
        artifacts to whichever step opened first and neither to the other.
        So *branch* names the child whose next ``step_started`` takes them,
        and the two queues drain together — the stretch's first, the
        child's over the top of it, because the more specific statement
        about a record is the one the record should carry.

        Still on the parent for both, because the child that will carry
        them may not exist yet: a campaign materialises a step's input
        artifacts before it builds the run that reads them.
        """
        with self._numbering:
            if branch:
                self._carried_by.setdefault(branch, {}).update(fields)
            else:
                self._carried.update(fields)

    def _take(self, branch: str = "") -> Dict[str, Any]:
        """What :meth:`carry` left, once.  Draining is the point: a field
        that arrived on every step would be a state restated rather than an
        event announced.

        **Called with :attr:`_numbering` already held** — by
        :meth:`_Branch.emit`, in the same breath as the allocation, which
        is what makes "exactly one step_started carries the plan" true of
        two children as well as of one.

        *branch* is the name of the child asking, so that what was carried
        *for it* comes back too, over the top of the stretch's own.
        """
        carried, self._carried = self._carried, {}
        if branch and branch in self._carried_by:
            carried = {**carried, **self._carried_by.pop(branch)}
        return carried

    def numbered(self, index: int) -> int:
        """*index* as it went out on the wire, for a caller that is not a
        record.

        The mission's own observer renumbers nothing, so this is the
        identity here; a stage's branch overrides it.  It exists because
        the **audit** needs the same number the stream carries: a loop
        counts its own steps from zero and the turn's sequence is the
        observer's, so an audit column filled in from the loop's counter
        would say "step 0" of two different children of one turn.  One
        owner of "what number is this step", asked rather than
        recalculated.
        """
        return index

    def branch(self, name: str = "", *, stage: bool = False,
               start_index: int = 0) -> "Observer":
        """A second observer for a child run, on the same sinks and log.

        The sinks and the :class:`Store` are shared **by identity**: one
        run, one log, one writer, whatever the records are called.  The
        child emits into what comes back and never learns that it is a
        child — which is the whole of what this is for, because a loop that
        knew would be a loop with a staged branch in it.

        *stage* is the one decision, and it is the difference between the
        two things a child run can be:

        * **the mission continued** (``False``) — the direct route of a
          staged turn, which is a whole agent answering the whole question.
          Its ``answer``, its ``grounding`` and its ``mission_finished``
          are the turn's, and only its ``mission_started`` is not: the
          parent announced the mission before triage, because triage is
          itself a call to the model and the contract's silence clause
          promises an opening ahead of the first one.  A second opening
          would render as a second mission.
        * **one stage of it** (``True``) — a plan step, whose bookkeeping
          belongs to the turn and not to it.  Only the five step-level
          records reach the stream, its ``index`` is renumbered into the
          parent's one sequence, and its opening *and* its closing are
          dropped — the turn's ``mission_finished`` is written where the
          turn ends, which is after the synthesizer and not after step
          three.

        *start_index* is where the global numbering begins, and it is ``0``
        everywhere except a resumed staged turn: those records go into the
        log an earlier stretch wrote, and numbering that started again
        would put two records with the same ``index`` in one run.  It is a
        **floor** on the parent's counter, applied when the first record
        of this branch is numbered rather than when the branch is built —
        see :class:`_Branch`.

        *name* is what every record of this child carries as ``branch``,
        and it is why a child of a mission with children should always have
        one: a consumer demultiplexing a parallel turn has nothing else to
        group on.
        """
        return _Branch(self, name, stage=stage, start_index=start_index)


class _Branch(Observer):
    """A child run's records, spoken as the parent's.

    What ``SwarmRunner._StageObserver`` and ``_OpenedAlready`` were, and
    they were two objects because they were reached as *callbacks* — a
    sub-runner was handed something record-shaped to call, and the two
    filters were the two shapes of that call.  A child is handed an
    :class:`Observer` now, so both are one subclass of one: the transform
    happens in :meth:`emit`, and what it emits into is the parent's own
    :meth:`Observer.emit` — the one choke point, where redaction happens
    and where the durable log is written.  One scrub, one append, one
    stream, whichever child spoke.

    Not a filter *beside* the parent but a caller *of* it, and that is the
    property that matters: there is no path from a child to a sink that
    does not pass through the parent, so a record a consumer saw is a
    record the transcript has.
    """

    #: What a **stage** contributes to the turn's stream: the records of
    #: work, and none of the bookkeeping.  A sub-mission's own opening and
    #: closing describe a mission a watcher must not be shown, and its
    #: ``answer`` is a step's summary rather than the turn's answer.
    _STAGE = frozenset({
        STEP_STARTED, REPLY_REJECTED, TOOL_CALL, TOOL_RESULT, GATE_REQUESTED,
        # A stalled endpoint is a fact about the TURN, not the stage: a
        # child's `model_state` reaches the watcher like the child's tool
        # calls do (with its `branch`), or a pane shows nothing and cannot
        # say why for exactly the sub-mission that is waiting.
        MODEL_STATE,
    })

    def __init__(self, parent: Observer, name: str = "", *,
                 stage: bool = False, start_index: int = 0):
        super().__init__(*parent.sinks, branch=name, store=parent.store)
        self._parent = parent
        self._stage = bool(stage)
        # A FLOOR on the parent's counter, and nothing is taken from it
        # here. This used to read the counter at the door and hold the
        # value as an offset, which was deterministic exactly while the
        # children were built one after another and each had finished
        # before the next existed: two children constructed in one breath
        # both read the same number and numbered their steps on top of it,
        # so the turn emitted two records called `index: 0`. Nothing about
        # the read was wrong — a number cannot be allocated before there is
        # a record to give it to.
        self._floor = max(0, int(start_index))
        #: This child's local ``index`` -> the number it took in the turn's
        #: one sequence.  A step emits several records under one index —
        #: its ``step_started``, its calls, its results — and they are one
        #: step and must all say the same number, so the allocation happens
        #: once per local index rather than once per record.
        self._numbers: Dict[int, int] = {}

    def emit(self, event: str, **fields: Any) -> None:
        """One of this child's records, renamed into the parent's stream."""
        if self._stage:
            if event not in self._STAGE:
                return
        elif event == MISSION_STARTED:
            return
        # ONE critical section on the parent, holding both facts that are
        # the turn's rather than this child's: which number this record
        # takes, and whether it is the record the pending `plan` rides.
        # Together, because "the plan goes on the first step of the
        # stretch" is a statement about the numbering.
        renumber = self._stage and "index" in fields
        carried: Dict[str, Any] = {}
        if renumber or event == STEP_STARTED:
            with self._parent._numbering:
                if renumber:
                    fields = dict(fields, index=self._allocate(
                        int(fields["index"])))
                if event == STEP_STARTED:
                    # BY NAME, so that a fact about ONE child reaches that
                    # child. What the turn carries — a plan, a resumption,
                    # a review — is a fact about the *stretch* and rides
                    # whichever step opens first, which is right. A
                    # campaign's `artifacts` is a fact about one step, and
                    # under a parallel wave the unkeyed queue would hand
                    # both steps' artifacts to whichever step got there
                    # first and none to the other.
                    carried = self._parent._take(self.name)
        if carried:
            # The record's own fields first and the carried ones after,
            # and a carried key REPLACES: a review the turn is carrying
            # is the review this step follows, whatever the child's own
            # supervisor had to say about the step before it.
            fields = {**fields, **carried}
        if self.name and "branch" not in fields:
            # Which child spoke, on every record this child emits — the
            # OPTIONAL field of `contract.COMMON_OPTIONAL`. `not in` and
            # not an overwrite, so that a branch of a branch keeps the
            # innermost name: the child that actually emitted the record
            # is the one a consumer can group on.
            fields["branch"] = self.name
        self._parent.emit(event, **fields)

    def numbered(self, local: int) -> int:
        """This child's step *local*, as the number the wire carries.

        Asked by :meth:`Run._dispatch` for the audit's ``step`` column, and
        answered out of the allocation :meth:`emit` already made — the
        ``step_started`` of a step is emitted before anything it dispatches,
        so the number exists by the time this is asked.  A step nothing has
        emitted yet is answered with the local number, which is what a run
        with no branch would have said anyway.

        Composed up the chain rather than returned flat, so a branch of a
        branch resolves through both.
        """
        if not self._stage:
            return self._parent.numbered(local)
        with self._parent._numbering:
            allocated = self._numbers.get(local)
        return self._parent.numbered(
            local if allocated is None else allocated)

    def _allocate(self, local: int) -> int:
        """This child's step *local*, as a number in the turn's sequence.

        **Called with the parent's numbering lock held.**  The first record
        of a step takes the next number the turn has; every later record of
        the same step is given the number that step already took.  So two
        children interleaving produce one strictly increasing sequence with
        no number used twice, and each child's own steps stay in the order
        it ran them — which is all a consumer needs to demultiplex on
        ``branch`` and all a consumer that ignores ``branch`` needs to read
        one ordered mission.
        """
        if local not in self._numbers:
            self._parent._next_index = max(self._parent._next_index,
                                           self._floor)
            self._numbers[local] = self._parent._next_index
            self._parent._next_index += 1
        return self._numbers[local]


# ── the client, the protocol, and the side channels ─────────────────────────


class _ModelStates:
    """One run's model-state reports, turned into records.

    The rule that keeps every recorded stream byte-identical lives here
    and nowhere else, and it is two sentences.  **A healthy call emits
    nothing**: ``asking`` and ``loaded`` are the two halves of a call
    that worked, ``step_started`` and ``answer`` already say so, and a
    scripted model that answers immediately therefore produces not one
    ``model_state`` record.  **A wait is announced once and closed
    once**: the words of
    :data:`~core.runtime.backends.state.WAITING` go out on the
    transition into them, and the ``loaded`` that follows goes out
    because it is the end of something a consumer is rendering.

    De-duplication is a run's business and not a backend's — three
    refused connects inside one retry budget are one fact — so it is
    held here, on the object a run shares with its children, rather
    than in four backends that would each have to remember what they
    last said.  Which is also why the lock: reports arrive from the
    worker thread a model call runs on and from the timer thread that
    notices a late first byte, and two children of one run may have two
    calls in flight.

    **Two channels, because two kinds of fact arrive here.**  Six of the
    words are facts about the ENDPOINT — it is cold, it is queued, it
    answered 503, nothing is listening — and one shared slot is right for
    them: a run shares this object with its children by identity, the
    endpoint is the same endpoint for all of them, and three children
    each saying ``absent`` about one dead socket is one fact told three
    times.  ``streaming`` is the first word that is a fact about ONE
    CALL, and the shared slot is wrong for it in both directions: two
    slow children collapse into a single record because the second one
    says the same word, and then the first child's ``loaded`` clears the
    flag while the second is still streaming, so the second's close is
    dropped as well.  So it gets a channel of its own, keyed by the step
    the call belongs to, and the endpoint channel is left exactly as it
    was.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        #: The last state EMITTED, and the ``retry_after_s`` it carried.
        #: The ENDPOINT channel — see the class docstring.
        self._last = ""
        self._retry: Optional[float] = None
        #: Whether a wait is outstanding — that is, whether a ``loaded``
        #: would be the end of something rather than the unremarkable
        #: second half of a call that worked.
        self._waiting = False
        #: The steps with a ``streaming`` wait outstanding.  The per-CALL
        #: channel: a set and not a flag, because two children of one run
        #: can be streaming at the same moment and each one's wait has to
        #: be closed by its own call's ending.
        self._streaming: set = set()

    def take(self, report: Any, observer: "Observer", *,
             index: Optional[int], started: List[float]) -> None:
        """One report, emitted or dropped.  Never raises into a call.

        *started* is the call's clock, and it is a mutable list rather
        than a number for two reasons.  It is **empty until the first
        report**, so a call nobody says anything about — every call in
        this repository's fixtures, every call to a library caller's
        ``chat_fn`` — does not so much as read
        :func:`time.monotonic`; and ``asking`` **rewrites** it, because
        the clock ``since_s`` is measured against should start when the
        request goes out and not when the loop began assembling it.
        """
        now = time.monotonic()
        if not started:
            started.append(now)
        if report.state == model_state.ASKING:
            started[0] = now
            return
        with self._lock:
            if report.state == model_state.STREAMING:
                # The per-CALL channel. Two children streaming at once is
                # two facts, not one word said twice, so the de-duplication
                # is per step and never against `_last`.
                if index in self._streaming:
                    return
                self._streaming.add(index)
            elif index in self._streaming:
                # Whatever this word is, it ENDS the streaming wait this
                # call opened, and it is always news: the endpoint
                # channel's de-duplication below is about a shared
                # socket, and this is about one call finishing. A
                # `loaded` here also closes any endpoint wait the same
                # call was carrying — a consumer holds one current state
                # per model, and this call is done either way.
                self._streaming.discard(index)
                self._waiting = report.state != model_state.LOADED
            elif report.state == model_state.LOADED:
                if not self._waiting:
                    # Nothing was ever wrong. This is the boring half of
                    # a healthy call, and dropping it is what keeps every
                    # stream recorded before this event existed
                    # byte-identical to the stream it produces today.
                    return
                self._waiting = False
            elif (report.state == self._last
                    and report.retry_after_s == self._retry):
                # The same word about the same wait. A changed
                # `retry_after_s` is not the same wait: a queue that went
                # from ten seconds to sixty is news.
                return
            else:
                self._waiting = True
            self._last, self._retry = report.state, report.retry_after_s
            fields: Dict[str, Any] = {}
            if index is not None:
                fields["index"] = index
            fields["state"] = report.state
            fields["provider"] = report.provider
            fields["model"] = report.model
            if report.detail:
                fields["detail"] = report.detail
            fields["since_s"] = round(max(0.0, now - started[0]), 3)
            if report.retry_after_s is not None:
                fields["retry_after_s"] = float(report.retry_after_s)
            # Inside the lock: `emit` writes a line to a durable log and
            # to whatever sinks a caller installed, and two threads
            # interleaving there is a corrupt transcript rather than a
            # racy counter.
            observer.emit(MODEL_STATE, **fields)


@dataclass
class Model:
    """What a run asks, how it reads the answer, and what the call cost.

    Not frozen, unlike the four above: :attr:`ledger` accumulates, and a
    caller that hands one in owns it.  Everything else here is settled
    before the first turn.

    ``ask`` is a **function** and not a client, which is the seam this
    harness has always had: the loop is confined to one injected callable
    and cannot ask a backend anything the caller did not offer.
    :attr:`usage_fn` and :attr:`tool_calls_fn` are nullary callables for
    the same reason — ``ask`` returns the reply and half a dozen callers
    depend on that shape, and handing the loop a client instead would give
    a deliberately confined loop something it could ask anything.
    """

    #: ``messages -> str`` or ``messages -> iterator of delta frames``.
    #: The CLI's ``chat_fn``.
    ask: Callable[..., Any]
    #: The same model with **no tools declared** — the CLI's
    #: ``plain_chat_fn``, which the supervisor, the router and the roles
    #: ask their questions through.  A question answered with a tool call
    #: is the failure it exists to prevent.  Read by the staged path.
    plain: Optional[Callable[..., Any]] = None
    #: :data:`~core.runtime.mission.JSON_PROTOCOL` or
    #: :data:`~core.runtime.mission.NATIVE_PROTOCOL`.
    protocol: str = JSON_PROTOCOL
    #: A :class:`~core.runtime.context_window.MissionWindow`, or ``None``
    #: for a loop that sends whatever it has accumulated.
    window: Optional[MissionWindow] = None
    #: Whether the caller's ``ask`` streams.  A fact about the request the
    #: caller builds, held here so one object answers "what is this model
    #: and how does it speak"; the loop reads the reply's *shape* and does
    #: not consult this.
    streaming: bool = True
    #: Whether the caller may ask for a JSON-shaped reply.  Read by the
    #: staged path's object-returning roles.
    json_mode: bool = False
    #: ``() -> Usage | None``, read after every call: what the provider
    #: said *that* call cost.  ``None`` accumulates nothing.
    usage_fn: Optional[Callable[[], Any]] = None
    #: ``() -> [{"id", "name", "arguments", ["arguments_raw"]}, …]``, read
    #: after every call under the native protocol.
    tool_calls_fn: Optional[Callable[[], Any]] = None
    #: A :class:`~core.runtime.usage.Rate`, or ``None``.  Only used to put
    #: ``cost`` beside the totals on ``mission_finished``.
    rate: Optional[Rate] = None
    #: An existing :class:`~core.runtime.usage.Ledger` to accumulate into,
    #: or ``None`` for a fresh one per run.
    #:
    #: ``None`` and not ``Ledger()``, which is what ``ROADMAP.md`` §2.6.1
    #: sketched, and the difference is behaviour: a ledger that lived on
    #: this object would be shared by every run of it, and a runner used
    #: twice would report the first run's tokens on the second.  "The
    #: caller's, or one per run" is what the loop has always done, and it
    #: is how a staged turn keeps ONE ledger across its sub-missions.
    ledger: Optional[Ledger] = None
    #: Raises an implicit output ceiling for one explicitly recorded retry.
    recover_output_budget: Optional[Callable[[Dict[str, Any]], Optional[int]]] = None

    #: What this model has already been heard to say about itself, so it
    #: is not said twice.  Built on first use rather than declared,
    #: because it is machinery and not a parameter: a caller constructing
    #: a :class:`Model` is describing what to ask and how, and has no
    #: opinion about de-duplication.  Not compared and not printed — two
    #: models are the same model on what they ask, not on what the
    #: endpoint has been up to.
    _states: Optional[_ModelStates] = field(
        default=None, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        if self.protocol not in PROTOCOLS:
            raise ValueError(
                f"protocol must be one of {', '.join(PROTOCOLS)}, got "
                f"{self.protocol!r}")

    @property
    def native(self) -> bool:
        """Whether this model is being spoken to in function calls."""
        return self.protocol == NATIVE_PROTOCOL

    @property
    def reviewer(self) -> Optional[Callable[..., Any]]:
        """The function a supervisor's review may be asked through, or
        ``None``.

        :attr:`plain` when there is one, because that is what it is for and
        because the CLI, the router and the roles all ask their questions
        through it.

        :attr:`ask` when there is not **and this is not a native run**, and
        that is the clause that makes the documented six-object example
        watched.  A review is a question to be answered, and the thing that
        must not happen is a model with a function namespace declared
        answering a question with a tool call — which is a fact about the
        *native* protocol, where the tools are functions and the decoder is
        constrained to them.  Under the JSON protocol ``ask`` is already
        plain chat: the catalogue lives in the system turn, and a review
        replaces that turn with its own.  So a library caller who wrote
        ``Model(ask=my_chat_fn)`` and never heard of ``plain`` gets the
        endless-loop catch, and a native caller who did not supply ``plain``
        gets no supervisor rather than a review answered with a tool call.

        ``None`` is therefore exactly one thing: a native run whose caller
        supplied no ``plain``.  Asking for no supervisor at all is a
        different statement and has a different spelling —
        :data:`NO_SUPERVISOR` on the :class:`Bounds`.
        """
        if self.plain is not None:
            return self.plain
        return None if self.native else self.ask

    def spend(self, ledger: Ledger,
              capture: Optional[SideChannels] = None) -> Dict[str, Any]:
        """Fold the last call into *ledger*; render its own field.

        Called once per step, immediately after :attr:`ask` returns, and
        the ``{"usage": …}`` it hands back is spread into whichever record
        that step goes on to emit — ``tool_call``, ``answer`` or
        ``reply_rejected``, the three records that follow a model call.

        ``{}`` when the provider reported nothing, so the field is
        **absent** rather than zero.  Never raises: a usage source that
        throws must not be able to end a mission, for the same reason an
        observer that throws cannot.

        The run's ledger is handed in rather than read off :attr:`ledger`,
        which is the caller's-or-none — see that field.  One owner of the
        fold either way: this is the only place :meth:`Ledger.add
        <core.runtime.usage.Ledger.add>` is called on a mission's turn.

        *capture* is **which call's** cost this is, and it is why the
        numbers are right when two children run at once.
        :attr:`usage_fn` reads a single ``last_usage`` slot on a client
        the children share by identity, and the write happens on a worker
        thread while the read happens whenever this coroutine is next
        scheduled — so a sibling finishing in between billed one child
        for the other's call.  Measured: a child whose call cost 100
        prompt tokens reported 1.  Handed the slot
        :meth:`Run._model_reply` opened around the call, there is nothing
        to race for; ``None``, or a slot nothing wrote to, falls back to
        :attr:`usage_fn` exactly as before — which is what a library
        caller's client, a replayed run and every ``ask`` that is a plain
        function get, and they are all serial.
        """
        if capture is not None and capture.filled:
            usage = capture.usage
        else:
            try:
                usage = self.usage_fn() if self.usage_fn is not None else None
            except Exception:                   # pragma: no cover - defensive
                usage = None
        recorded = ledger.add(usage)
        return {"usage": recorded.as_record()} if recorded is not None else {}

    @contextmanager
    def watching(self, observer: "Observer", *, index: Optional[int] = None):
        """Turn this call's backend state reports into ``model_state``.

        **The one emitter.**  Before Phase 11 these words would have had
        to be emitted from ``chat_fn``, ``plain_chat_fn``, the critic and
        the reading tier — four places, which is four places to disagree
        about what ``queued`` means.  A run touches a backend in exactly
        one place now (:meth:`Run._model_reply`, through :attr:`ask`), so
        this wraps that place and nothing else has to know the vocabulary
        exists.

        What a backend reports is
        :mod:`core.runtime.backends.state`'s business and what reaches
        the wire is :class:`_ModelStates`'s: a healthy call says nothing,
        a wait is announced once, and the ``loaded`` that ends it is the
        only ``loaded`` a consumer sees.  The sink is installed in a
        :class:`~contextvars.ContextVar`, so it follows the call onto the
        worker thread :func:`asyncio.to_thread` puts it on and onto the
        timer thread that notices a late first byte, and it is taken down
        on the way out even when the call raised.

        *index* is the step the call belongs to, and ``None`` is honest
        for a call that belongs to no numbered step — the field is
        OPTIONAL on the record for exactly that reason.  A call made
        through :attr:`plain` outside this context — the staged path's
        router, planner and synthesizer, today — reports into nothing,
        which is the same silence those calls have always kept.  Wrapping
        one is this context manager, one line, whenever somebody decides
        a watcher should hear about it.
        """
        if self._states is None:
            self._states = _ModelStates()
        states = self._states
        # Empty, and filled by the first report — a call nobody says
        # anything about does not read the clock at all. See
        # :meth:`_ModelStates.take`.
        started: List[float] = []

        def sink(report: Any) -> None:
            states.take(report, observer, index=index, started=started)

        with model_state.watching(sink):
            yield


# ── running a coroutine from code that is not one ───────────────────────────


def _to_completion(coro: Any) -> Any:
    """Run *coro* to completion and hand back what it returned.

    The whole of :meth:`Run.run`, and the one place this package decides
    what "a synchronous caller of an asynchronous loop" means.  Two cases,
    and the second is the one worth the words.

    **No loop is running on this thread** — every caller in this
    repository, and every library caller with a script.
    :func:`asyncio.run` gives the coroutine a fresh loop, runs it, cancels
    whatever it left behind and closes the loop.  A fresh loop per run and
    not one kept warm on the side: a loop that outlived the run would
    outlive the run's cancellation scope too, and a second run of the same
    :class:`Run` would inherit a callback queue nobody could point at.

    **A loop IS running on this thread** — a caller inside ``async def``
    who reached for ``run`` instead of ``arun``.  The coroutine goes to a
    worker thread with a loop of its own and this thread blocks on the
    result.  It is not what that caller should write — ``await
    run.arun(…)`` is, and it is one word shorter — but the alternative to
    answering them is :func:`asyncio.run` raising ``cannot be called from
    a running event loop`` on a method that has been synchronous since the
    first version of this harness, and a refactor that turns a working
    call into an exception is a refactor that changed something.  It
    blocks the loop it was called from, exactly as any synchronous call in
    a coroutine does; it does not deadlock, which is the property that
    matters and the one there is a test for.

    A child run never takes the second path.  A parent inside
    :meth:`Run.arun` awaits ``child.arun(...)`` — one loop, one thread,
    and the numbering, the ledger and the store shared by identity the way
    :meth:`Run.child` promises.
    """
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    # One thread, joined before this returns, and shut down with it: this
    # is a blocking call the caller asked for, not a background one.
    with ThreadPoolExecutor(max_workers=1,
                            thread_name_prefix="judais-run") as pool:
        return pool.submit(asyncio.run, coro).result()


# ── the loop ────────────────────────────────────────────────────────────────


class Run:
    """Seed the plan with a tool catalogue, then let the model drive.

    The loop itself — what a step is, what an answer is worth, what a
    dispatch emits — is unchanged from
    :class:`~core.runtime.mission.MissionRunner`, whose ``Parameters``
    section is still the long-form documentation of everything the six
    objects carry.  What is new is only that they arrive as six objects.

    Everything mutable about a run lives on **this** object and not on the
    six: the result store, the plane baseline, the pending plane news, the
    wind-up flag.  The six describe the run; this runs it.
    """

    def __init__(self, personality: Personality, plane: ToolPlane,
                 bounds: Bounds, store: Store, observer: Observer,
                 model: Model):
        self.personality = personality
        # THE DEFAULT SUPERVISOR, resolved once, here, and written onto the
        # `Bounds` this run keeps — so `child()`, which hands children this
        # object, hands them the same watcher and therefore ONE review
        # budget for the turn, exactly as it hands them one clock. A child
        # arrives with the parent's bounds and finds the supervisor already
        # on it, so nothing is built twice.
        #
        # Through `Model.reviewer`, which owns which function a review may
        # be asked through — see it for why a native run needs `plain` and
        # a JSON one does not.
        bounds = self._supervised(bounds, model)
        self.bounds = bounds
        self.store = store
        self.observer = observer
        self.model = model
        # A ticket does ONE thing: its tool leaves the gated set for this
        # run. Here, because this is where a Store's decision and a
        # ToolPlane's set meet, and through the ticket's own subtraction so
        # that the direct path, the staged path and the opening frame
        # cannot disagree about which tools are gated. The plane is left
        # alone — the same object, shared with a parent or a child — when
        # the ticket subtracts nothing from it.
        if store.ticket is not None:
            widened = frozenset(store.ticket.widen(plane.gated))
            if widened != plane.gated:
                plane = replace(plane, gated=widened)
        self.plane = plane
        if self.personality.deferred_skills is not None:
            library = self.personality.deferred_skills.clone()
            if plane.store_branch:
                library.tool_name += "_" + hashlib.sha256(
                    plane.store_branch.encode()).hexdigest()[:12]
            self.personality = replace(self.personality, deferred_skills=library)
        self._initial_personality = self.personality
        if self.model.native and ANSWER_TOOL in self.offered:
            # Refused at construction, and refused rather than worked
            # around. Under `tool_choice="required"` the model's only way
            # to finish is a call to `mission_answer`, so a bus tool of
            # that name would make finishing and calling that tool the
            # same act — and renaming either one here would leave a name
            # that is right on the wire and wrong in the catalogue.
            raise ValueError(
                f"the {NATIVE_PROTOCOL} protocol finishes by calling "
                f"{ANSWER_TOOL!r}, and this mission offers a tool of that "
                f"name. Rename the tool, drop it from the mission's set, "
                f"or run with --protocol {JSON_PROTOCOL}.")
        #: The mission's result store.  One per run object, cleared per
        #: run, and adopted whole from a resumption.  Not :attr:`store`,
        #: which is the durable log — see :class:`Store`.
        self.results = MissionResultStore()
        #: Set by a `stuck` verdict: the next turn is the LAST one, and it
        #: is a request for the best answer the run can write. Per run, so
        #: `run` resets it.
        self._winding_up = False
        #: Whether the step that just ran was a grounding repair turn — the
        #: one path that legitimately continues after an answer, and
        #: therefore the one thing that may follow a wind-up turn.
        self._repairing = False
        #: Whether this run's watcher takes the ``progress`` keyword.  See
        #: :meth:`_supervise`: a watcher written against the seam as it was
        #: before Phase 19 takes ``(objective, ledger=…)`` and nothing
        #: else, and is asked the older question from then on rather than
        #: probed once a step.
        self._watcher_reads_progress = True
        #: The last complete answer this run WROTE and did not return.
        #:
        #: There is exactly one way to write one and not return it — a
        #: grounding repair sends the model back around — and there are
        #: three ways for the run to then end without ever writing another:
        #: the wind-up turn does not answer, the step ceiling arrives, or
        #: the model spends the rest of the run on refused tool calls. All
        #: three end with a consumer holding an outcome word over a draft
        #: it has already been streamed delta by delta. See
        #: :attr:`~core.runtime.mission.MissionTranscript.draft`.
        self._draft = ""
        #: What the bus had registered when this run started, or ``None``
        #: before one has. The baseline for "the plane GREW", so a tool that
        #: was on the bus and deliberately left out of the closed set can
        #: never wander into it later.
        self._baseline: Optional[set] = None
        #: The compiled-context block this run last put in the message
        #: list, held **by identity** so the next step can take that exact
        #: message back out. One live view, never an accumulating log: see
        #: :meth:`_compile_context`. ``None`` on every run that did not ask
        #: for one, which is every run by default.
        self._compiled: Optional[Dict[str, Any]] = None
        #: What changed since the last step boundary, rendered (``+mcp.x``,
        #: ``-mcp.y``) and waiting to be told to the model. Drained by
        #: :meth:`_plane_news`, which is the one place a step decides whether
        #: its system turn is the same bytes as the last one's.
        self._pending: List[str] = []
        # The instant the MISSION began, on `time.monotonic`. A staged run
        # hands its own down so a sub-mission's `mission_finished` counts
        # from triage, not from the sub-mission; `None` means "this run's
        # own start", set in `run`. Resolved here and not on `Bounds`,
        # which is frozen and may be shared with a parent that started
        # earlier.
        self._started_at = bounds.started_at
        # Asked once, of this bus, at construction — not per dispatch, and
        # not by declaring a flag a caller has to remember to set. See
        # `_deadline_ceiling` for why a mission may not simply pass one.
        self._bus_takes_deadline = plane.takes_deadline()
        # The same probe of the same signature, for the audit's step
        # column. A bus that does not name `step` gets no step, exactly as
        # a bus that does not name `deadline_s` gets no seconds.
        self._bus_takes_step = plane.takes_step()

    @staticmethod
    def _supervised(bounds: Bounds, model: Model) -> Bounds:
        """*bounds* with :attr:`Bounds.supervisor` resolved.

        Three cases and they are the three a caller can mean:

        * :data:`NO_SUPERVISOR` — normalised to ``None``, which is what
          every reader downstream tests for.  One spelling of "unwatched"
          reaches the loop;
        * an object — the caller's, untouched.  The CLI builds one with the
          run's context window and usage meter and passes it in, and a
          child arrives holding its parent's;
        * ``None`` — the default, built from :meth:`Model.reviewer`.
          ``None`` again when that is ``None``, because a supervisor with
          nothing to ask is not a supervisor.

        Frozen and shared, so it is written with :func:`~dataclasses
        .replace` onto a copy; the caller's :class:`Bounds` is left as it
        was.  The copy is what this run keeps and what its children are
        handed, which is how the review budget stays one budget.
        """
        if bounds.supervisor is NO_SUPERVISOR:
            return replace(bounds, supervisor=None)
        if bounds.supervisor is not None:
            return bounds
        reviewer = model.reviewer
        if reviewer is None:
            return bounds
        return replace(bounds, supervisor=Supervisor(
            reviewer, window=model.window, usage_fn=model.usage_fn))

    def child(self, *, personality: Optional[Personality] = None,
              bounds: Optional[Bounds] = None, branch: str = "",
              stage: bool = False, start_index: int = 0,
              ledger: Optional[Ledger] = None) -> "Run":
        """A sibling run: same store, same observer, same model, same plane.

        Shared **by identity**, which is the whole of what the object is
        for.  One :class:`Store` is one durable log and one approval
        store; one :class:`Observer` is one stream; one :class:`Model` is
        one ledger and therefore one invoice; one :class:`Bounds`, unless
        another is handed in, is one clock and **one supervisor** — the
        review budget a staged turn has to share for the same reason the
        clock is shared.

        What a caller overrides is what genuinely differs between a
        mission and its steps: the prompt the step is given
        (*personality*), and — rarely — a narrower set of bounds.  There
        is deliberately no step *portion*: the ceiling is an operator's
        and is not divided among children, and what watches a child going
        nowhere is the supervisor they share — which a narrower *bounds*
        does not take away, see :meth:`_child_bounds`.

        *branch* names the child, and it names it in **two** places at
        once, which is why it is one argument: every record this child
        emits carries it as the OPTIONAL ``branch`` field
        (:meth:`Observer.branch`), and its result store is published under
        it so that two children on one bus do not collide on
        ``mission_result`` (:meth:`ToolPlane.lease`).  Those are the same
        fact — which child this is — and a caller that had to state it
        twice would eventually state it twice differently.  *stage* says
        what kind of child this is — the mission continued, or one stage
        of it; see :meth:`Observer.branch`, which documents both.
        *start_index* is where a resumed turn's numbering picks up.

        *ledger* is what makes children **gatherable**.  Handed one, the
        child spends into it rather than into the model's own, and the
        caller folds it back at the join through
        :meth:`~core.runtime.usage.Ledger.absorb` — single-threaded, in an
        order the caller chooses, so a turn's totals are the same numbers
        whichever child finished first.  ``None`` is a child sharing the
        parent's ledger by identity, which is what a child that runs alone
        should do: the direct route of a staged turn ends the turn, and its
        ``mission_finished`` carries the *turn's* invoice including the
        router call that chose it.

        A child with neither a name nor a stage shares the parent's
        observer outright, which is the only shape in which a child's
        ``mission_started`` still reaches a watcher.  Every caller in this
        package names its children, because every one of them is a child
        of a run that has already announced itself.

        **A child is awaited, not run.**  ``await child.arun(...)`` from
        inside a parent's :meth:`arun` is one loop, one thread and one
        numbering; ``child.run(...)`` from the same place would answer
        correctly and answer on a loop of its own, which is a child whose
        records were emitted from somewhere else and a sibling that could
        not be gathered beside it.  The synchronous façade is for a
        synchronous caller — see :func:`_to_completion`.

        The **plane is shared, and its offered set with it**.  That is the
        one thing a sub-mission did not get before: each built its own
        plane from the manifest's list, so a tool that arrived mid-turn
        was offered to the step that learned about it and to no later one.
        One plane is one answer to "what may be called now" for the whole
        turn, which is what a closed set is for.  A named child gets a
        *lease* of it — the same bus, the same live offered list, the same
        gated set, all by identity, with only the result store keyed to
        this child; see :meth:`ToolPlane.lease`.
        """
        return Run(
            personality if personality is not None else self.personality,
            self.plane.lease(branch) if branch else self.plane,
            self._child_bounds(bounds),
            self.store,
            self.observer.branch(branch, stage=stage,
                                 start_index=start_index)
            if (branch or stage) else self.observer,
            self.model if ledger is None
            else replace(self.model, ledger=ledger),
        )

    def _child_bounds(self, bounds: Optional[Bounds]) -> Bounds:
        """*bounds* for a child of this run — the parent's when none.

        The one thing added to a caller's own: **this turn's supervisor**.
        A narrower :class:`Bounds` handed in is a caller saying "this child
        has less clock" or "this child has fewer steps"; it is never a
        caller asking for a second review budget, and left alone it would
        be one — :meth:`__init__` would build the child a supervisor of its
        own, and a plan that loops across its steps would be a pattern
        neither half could see.  Stated here rather than left to every
        caller of :meth:`child` to remember, which is what
        :meth:`~core.runtime.swarm.SwarmRunner._child_bounds` does by
        starting from the turn's object.

        A caller that genuinely wants a child watched separately hands in a
        supervisor; one that wants a child watched by nothing hands in
        :data:`NO_SUPERVISOR`.  Both are untouched here.
        """
        if bounds is None:
            return self.bounds
        if bounds.supervisor is None and self.bounds.supervisor is not None:
            return replace(bounds, supervisor=self.bounds.supervisor)
        return bounds

    @property
    def run_id(self) -> str:
        """The run this loop's records are being recorded under, or ``""``.

        Readable because the id is the only handle a caller has on the
        transcript afterwards, and the store — not the runner and not the
        CLI — is the one that hands it out.
        """
        return self.store.run_id

    @property
    def protocol(self) -> str:
        """Which protocol this loop is speaking, :data:`JSON_PROTOCOL` or
        :data:`NATIVE_PROTOCOL`.

        Readable because the caller that built the ``chat_fn`` has to
        declare the matching request, and a resume has to rebuild the
        matching messages — two decisions made outside this object about
        a fact it holds.
        """
        return self.model.protocol

    @property
    def offered(self) -> List[str]:
        """Every tool name the model may name **now**: the set, plus the store.

        ``now`` is the whole of what this property grew into.  A mission's
        set used to be fixed at construction, and a plane that changed under
        a running mission — an MCP server registering a tool and notifying,
        which the bridge picks up and the bus registers — was invisible to
        it: the model named the new tool and was told there is no such tool.
        See :meth:`_relearn_the_plane`.

        Everything that has to agree about what is offered reads THIS: the
        catalogue in the system turn, the membership check that refuses a
        name, the opening frame's ``catalogue``, and — through
        ``plane_changed`` — the function schemas a native request declares.

        The memory tools are here for the same reason the store tool is:
        they are registered by this run, for this run, and a model told in
        its system turn to call ``memory_recall`` must find it in the
        catalogue and must not be refused when it names it.  With no bank
        this returns exactly what it always returned.
        """
        names = list(self.plane.offered)
        library = self.personality.deferred_skills
        if library is not None:
            names = [name for name in names if library.exposes(name)]
            names.append(library.tool_name)
        if self.plane.store_tool:
            names.append(self.plane.store_tool)
        if self.store.task is not None:
            names.append(TASK_TOOL)
        if self.personality.memory is not None:
            names.extend(name for name in self.personality.memory.tool_names()
                         if name not in names)
        return names

    # ── the plane, when it changes underneath a running mission ─────────

    def _relearn_the_plane(self, resync: bool = False) -> List[str]:
        """Reconcile :attr:`offered` against the bus.  Returns what changed.

        Called at the three moments it can matter, and the second two are
        there because of a thread this loop does not own.  **After a
        dispatch** is when a tool like ``add_a_tool`` has just told a server
        to register something.  **At the step boundary** is where the model
        can still be TOLD, and it is a second look because the bridge
        re-lists on its own thread and the registration can land after the
        call that caused it returned.  **Before refusing a name the model
        wrote** is where the same race would otherwise cost a turn: a
        mission that looked once and never again would say "no such tool"
        about a tool that arrived while the reply was being written.

        *resync* is what turns the second and third of those from *likely*
        into *deterministic*.  A second look at a cache is still a look at
        a cache: it catches the registration that landed in the meantime
        and misses the one that has not, which is why the same mission
        passed in three configurations and failed in two — the slower
        configurations gave the background re-list time and the faster ones
        did not (``EVAL.md`` §12).  With it, :meth:`ToolPlane.resync` pulls
        the registry up to date *before* this reads it, bounded by the
        source, so the catalogue on the next ``step_started`` is the plane
        at that boundary and not the plane as of whenever a notification
        happened to arrive.  Off after a dispatch: the boundary is a few
        microseconds away and will pay for the round trip once instead of
        once per call.

        Two directions, and they are not symmetrical:

        * a name the bus GREW joins only if ``admits`` says so, and only if
          it was not registered when this run started.  Both halves matter.
          The manifest's closed set is the whole governance story of a
          mission, and a run that widened itself by whatever a server
          decided to advertise would have no closed set at all; and the
          baseline is what stops a *local* tool the closed set deliberately
          left out — ``run_shell_command``, sitting on the bus for every
          other caller — from being read as an arrival.
        * a name the bus LOST goes, and needs nobody's permission.  There is
          no governance question in withdrawing a tool: the call would fail
          at the far end anyway, and leaving it in the catalogue spends a
          step teaching the model that.  Only names that were registered at
          the start are dropped, so a caller offering a name its bus never
          held keeps whatever it was doing.

        The ``plane_changed`` callback fires here and only here, with the
        new whole list, so the one owner of *what is offered now* is the one
        that tells everybody else.
        """
        if self._baseline is None:
            return []
        if resync:
            self.plane.resync()
        registered = self.plane.registered()
        if registered is None:
            return []
        now = set(registered)
        offered = set(self.plane.offered)
        grew = [name for name in registered
                if name not in self._baseline and name not in offered
                and name != self.plane.store_tool]
        joined = list(grew)
        if self.plane.admits is not None and grew:
            allowed = set(str(name) for name in
                          self.plane.admits(grew, self.offered))
            joined = [name for name in grew if name in allowed]
        gone = [name for name in self.plane.offered
                if name in self._baseline and name not in now]
        self._baseline = now
        if not joined and not gone:
            return []
        self.plane.offered[:] = [name for name in self.plane.offered
                                 if name not in gone] + joined
        changes = [f"+{name}" for name in joined] + [f"-{name}" for name in gone]
        self._pending.extend(changes)
        if self.plane.plane_changed is not None:
            try:
                self.plane.plane_changed(self.offered)
            except Exception:                   # pragma: no cover - defensive
                # A caller's hook is not allowed to end a mission, for the
                # reason an observer is not: the run has a catalogue that is
                # right and, at worst, a declared namespace that is one tool
                # behind — a tool the model cannot call, not a wrong answer.
                pass
        return changes

    def _offers(self, name: str) -> bool:
        """Whether the model may call *name* — asked of the plane, not a list.

        The last look before a refusal.  ONE owner for the question, so the
        JSON branch and the native one cannot disagree about which names are
        real, and so that "no such tool" stays a statement about the bus
        rather than about a snapshot of it taken some steps ago.
        """
        if name in self.offered:
            return True
        self._relearn_the_plane(resync=True)
        return name in self.offered

    def _plane_news(self) -> List[str]:
        """What changed since the last step boundary, and clear it."""
        news, self._pending = list(self._pending), []
        return news

    @property
    def gated(self) -> List[str]:
        """Offered tools that need a person, in catalogue order."""
        return [name for name in self.offered if name in self.plane.gated]

    # ── asking the model ────────────────────────────────────────────────

    async def _model_reply(
            self, messages: List[Dict[str, Any]],
            index: int, capture: Optional[SideChannels] = None) -> Tuple[str, SideChannels]:
        """The model's reply and this call's side channels, together.

        **Together** is the second half of the signature and the reason it
        has one.  What a call cost (``last_usage``) and what it decided
        (``last_tool_calls``) are two slots on the client, written by the
        backend when the call finishes and read by the caller whenever it
        is next scheduled.  With one mission in flight the gap between
        those two moments holds nothing.  With two children of one ``Run``
        gathered — sharing a client by identity, each call on its own
        worker thread — a sibling can finish inside the gap and overwrite
        both, and then the cost of one child's call is billed to the other
        and a native turn dispatches the other child's decision.  Measured
        before the fix: a child whose call the provider priced at 100
        prompt tokens reported 1.

        So the slot is opened *here*, around the call and its drain, by
        :func:`~core.runtime.backends.base.capturing`, and handed back with
        the reply it belongs to.  Nothing downstream has to know when the
        next call will clear the client.

        ``chat_fn`` may return a ``str`` — every test in this repo, every
        library caller, and any deployment that turned streaming off —
        and the loop below is byte for byte the loop that has always run
        for those.  It may instead return an **iterator of delta frames**,
        which is the other shape
        :meth:`core.runtime.backends.base.Backend.chat` has always had,
        and then the frames are drained here: the answer's own fragments
        go out as ``answer_delta`` records as they decode, and what comes
        back is the same complete reply string the non-streamed call
        would have returned.

        Everything after this line is therefore unchanged.  ``_parse``
        reads the same object, the native branch reads the same
        decisions — the backend files them when the iterator is
        exhausted, which is why the slot stays open across the drain and
        not only across ``ask`` — and the ``answer`` record still carries
        the WHOLE text and is still emitted, always, even when the deltas
        already added up to it.

        ``part`` restarts at 0 for every model call.  A step is one call,
        so a grounding repair turn — a further step, with its own
        ``index`` — streams again from part 0, and the consumer's rule of
        replacing provisional text when an ``answer`` arrives makes that
        right without anything here having to remember the last one.

        **The call itself goes to a worker thread.**  ``ask`` is a
        synchronous callable — every backend in this tree is, and
        rewriting them is not this lane's — and it is where a mission
        spends most of its wall clock: on a 59 tok/s endpoint one answer
        is tens of seconds inside one function call.  Awaited through
        :func:`asyncio.to_thread`, those seconds are seconds the loop can
        spend elsewhere, which is what lets two children of one run have
        two calls in flight at once.  Nothing about the request or the
        reply changes: the same list of messages goes to the same
        callable and the same string comes back, and the thread it
        happened on is not a fact any record carries.

        The frames of a streamed reply are then awaited one at a time —
        see :func:`~core.runtime.answer_stream.adrain`, which shares the
        one fragment cut with the synchronous drain — so ``answer_delta``
        goes out *as* the answer decodes rather than after it, which is
        the whole reason that record exists.  A source that is already
        asynchronous is iterated as one; no backend here is yet, and
        refusing one would be this loop having an opinion about a shape
        it does not need to hold.

        **The whole of it happens under :meth:`Model.watching`**, which
        is why ``model_state`` has one emitter: this is the only place a
        run touches a backend, and the watch covers the call *and* the
        drain, because a streamed reply's frames are decoded lazily and a
        server that stalls between the headers and the first token stalls
        inside the ``for`` loop rather than inside ``ask``.  A call
        nobody's backend says anything about costs a
        :class:`~contextvars.ContextVar` set and nothing else.
        """
        with capturing(capture) as capture, self.model.watching(self.observer,
                                                         index=index):
            got = await asyncio.to_thread(self.model.ask, messages)
            if isinstance(got, str):
                return got, capture
            if got is None or not (hasattr(got, "__iter__")
                                   or hasattr(got, "__aiter__")):
                return str(got or ""), capture

            part = 0

            def on_delta(text: str) -> None:
                nonlocal part
                self.observer.emit(ANSWER_DELTA, index=index, part=part,
                                   text=text)
                part += 1

            return await adrain_answer(got, on_delta,
                                       native=self.model.native,
                                       answer_tool=ANSWER_TOOL), capture

    # ── the catalogue ───────────────────────────────────────────────────

    def catalogue(self) -> str:
        """Render the bus's own descriptions; do not restate them.

        ``describe_tool`` is what ``tools/list`` became once it crossed
        the bridge.  Rewriting it here would be a second copy of a tool's
        contract, and the two would disagree the first time a server
        changed a description.

        Arguments are rendered from the tool's own JSON Schema and not
        from a list of names.  ``limit (integer)`` and ``type (string:
        dataset|model)`` are the difference between a first call that
        works and three refused ones spent discovering that ``type``
        is not free text — and on a 59 tok/s local model, three refused
        calls is most of a mission's budget.
        """
        lines = []
        for name in self.offered:
            info = self.plane.bus.describe_tool(name)
            if "error" in info:
                continue
            desc = info.get("description") or ""
            # Marked in the catalogue rather than withheld from it. See the
            # `gated` parameter: "there is no tool named X" is false and a
            # model told it reroutes around a capability it actually has.
            mark = (" [NEEDS APPROVAL — propose it and a person decides; the "
                    "call is not made until they do]"
                    if name in self.plane.gated else "")
            lines.append(f"- {name}: {desc}{mark}".rstrip())
            arguments = info.get("arguments") or summarize_input_schema(
                info.get("input_schema")
            )
            if arguments:
                lines.append(f"    arguments: {arguments}")
        return "\n".join(lines) if lines else "(no tools available)"

    def opening(self, objective: str) -> Dict[str, Any]:
        """The ``mission_started`` fields for this run.

        **One builder, and there are two emitters.**  This loop emits it
        from :meth:`run`; the staged path emits it before triage, because
        triage is itself a call to the model and the contract's silence
        clause promises an opening ahead of the first one.  Those were two
        hand-written dicts, and the second one's own comment admitted it —
        which is the arrangement that let ``grounding`` ship six of the ten
        fields its contract requires.  A consumer must not be able to read
        an internal decision of this harness (*which route did the router
        take*) off a record that promises it one vocabulary, and the only
        way to promise that is for there to be one place the record is
        built.

        Every field comes off an owner and none is restated here:
        :attr:`offered` is the plane's live set plus the store tool,
        :attr:`gated` is that set narrowed by the plane's gated names (a
        ticket having already been spent at construction),
        ``sandbox``/``audit_ref``/``profile`` are the three facts read off
        the bus, and ``schema_version`` is first and on the FIRST record so
        a consumer that is going to refuse this stream refuses it before it
        has rendered anything from it.

        ``history`` is a count and not the turns: a watcher needs to tell a
        seeded conversation from a cold start, and the turns themselves
        already travelled once.
        """
        return {
            "schema_version": SCHEMA_VERSION,
            "objective": objective,
            "catalogue": self.offered,
            "gated": self.gated,
            "max_steps": self.bounds.max_steps,
            "history": len(self.personality.history),
            **({"history_checkpoint": 1}
               if getattr(self, "_history_checkpoint_expected", False) else {}),
            # The word the bus's actual runner answers to — `bwrap` or
            # `none` — so a consumer learns from the opening frame whether
            # this mission's tool subprocesses are isolated, without
            # inferring it from the host.
            "sandbox": self.plane.sandbox,
            # The file every dispatch below is written to, and `None` says
            # there is no such file because somebody turned auditing off in
            # as many words. A consumer that finds no audit log and no
            # field cannot tell that from a harness that failed to open one.
            "audit_ref": self.plane.audit_ref,
            **_run_field(self.store.run_id),
            **_protocol_field(self.model.protocol),
            **self.plane.profile_field,
            # What an operator pre-authorised beyond that profile, and
            # ABSENT on every run they did not — so "what may this run do"
            # is answerable off the opening frame rather than off a profile
            # name that a `--grant` has made only half of the answer.
            **self.plane.granted_field,
        }

    def seed(self, objective: str) -> List[Dict[str, str]]:
        """The PLAN-phase messages: persona, protocol, catalogue, conduct,
        history, objective.

        The prior turns sit between the system prompt and the current
        question, so what the model receives is a genuine multi-turn
        conversation whose newest user message is the objective.  The
        objective must arrive **without** the history also folded into it
        as text — a caller that does both injects every prior turn twice,
        once where the model attends to it and once where it does not.

        Fresh dicts each call: the loop appends to the list this returns,
        and a runner run twice must not find its history aliased to a
        previous run's messages.

        **THE ORDER IS THE POINT, AND IT IS MOST-CONSTANT-FIRST.**  A
        served endpoint (vLLM, TRT-LLM) caches the KV of a prompt's
        *prefix* and reuses it for the next request that begins with the
        same bytes.  This harness re-sends the whole system turn on every
        step of every mission, so the longest byte-stable prefix is the
        cheapest thing available and it costs nothing but discipline:

        1. the **persona**, and behind it the skill's operational prose —
           one deployment, one string, the same for every mission it ever
           runs, and the same for every sub-mission of a staged one (the
           executor's extra paragraph is appended, not prepended, by
           :meth:`~core.runtime.swarm.SwarmRunner._execute_step`);
        2. the **protocol** — a module constant, the same for every run of
           every version of this package, and its text says "the
           catalogue below";
        3. the **catalogue** — the same for every step of one mission, and
           different the moment a mission is offered a different tool set;
        4. the **conduct** — :data:`~core.runtime.prompts.GOVERNED_PLANE`,
           a module constant, and BELOW the catalogue on purpose: see the
           position paragraph below.  Within one mission the catalogue is
           as constant as the conduct, so every step still re-renders the
           same bytes; across missions with different planes the shared
           prefix is one section shorter, a cost that was measured and
           paid (the position paragraph says for what);
        5. the seeded ``--history`` turns, then the objective, which is
           where this turn stops being like the last one.

        Everything the step produces goes strictly **after** the objective:
        the loop appends, and :meth:`_fit`'s compaction notice is inserted
        after the pinned prefix that this method defines.  A notice, a
        resumption sentence or a timestamp placed above the objective would
        move the bytes under the cache on every single step, which is the
        one way to make the whole arrangement worth nothing.

        Nothing here is run-specific and nothing here is a clock: no run
        id, no ``audit_ref``, no sandbox name, no date.  Two runs of the
        same mission against the same bus produce byte-identical messages
        up to and including the objective, and there is a test that says so.

        **The memory hint is the one thing that rides with the objective**,
        and it rides *here* rather than in the system turn precisely
        because of the paragraph above.  It is a list of note TITLES —
        "2 remembered notes may bear on this: …" — and it depends on the
        objective, so putting it above the objective would move the cached
        prefix on every single run for the sake of ~150 tokens.  Beside the
        objective it costs one turn's tokens and nothing else, and the
        model decides whether to spend a call on ``memory_recall``.  A bank
        with nothing that scores renders nothing, and no bank at all
        renders the objective by itself — the same dict, the same bytes.
        """
        self._seed_objective = {"role": "user", "content": self._objective_turn(objective)}
        return [
            self.system_turn(),
            *(dict(turn) for turn in self.personality.history),
            *([{"role": "assistant", "content": self.store.task.projection()}]
              if self.store.task is not None else []),
            self._seed_objective,
        ]

    def _objective_turn(self, objective: str) -> str:
        """The objective, and the memory hint when there is one.

        Never raises: a bank that cannot be read is a bank that offers no
        hint, and a run must not fail at its first message because a SQLite
        file was locked.
        """
        bank = self.personality.memory
        if bank is None:
            return objective
        try:
            hint = bank.hint(objective)
        except Exception:                       # pragma: no cover - defensive
            hint = ""
        return f"{objective}\n\n{hint}" if hint else objective

    def system_turn(self) -> Dict[str, str]:
        """The system message, rendered from what is offered NOW.

        One owner, and it has two callers for a reason that is the whole of
        the byte-stability argument above: :meth:`seed` builds it once at the
        start of a run, and :meth:`_loop` builds it AGAIN — replacing
        ``messages[0]`` in place — on the one kind of step whose prefix is
        legitimately different from the last one's, the step after the tool
        plane changed.

        **A changed catalogue is a different prefix, and that is correct.**
        The rule was never "the bytes never move"; it is "the bytes never
        move for a reason nobody can point at".  A prefix that shifted
        because a server registered a tool costs one cache miss and buys a
        model that can name the tool; a prefix that shifted because a
        timestamp was rendered into it costs a cache miss per step and buys
        nothing.  Every other step re-renders to the same bytes, because
        every input to this method is the same as it was.

        **The conduct is the fourth section, between the catalogue and
        core memory, and the position is a measurement.**  It sat between
        the protocol and the catalogue until 18 Aug 2026, on the argument
        that two module constants belong adjacent.  The reference
        deployment then measured adherence on a 20b model at server
        sampling: the look-it-up and name-both-candidates sentences were
        followed roughly half the time from the middle of the prompt.
        Recency is the one prompt-shaped lever a framework has, so the
        conduct now lands *after* the list of tools it governs — the last
        constant thing the model reads before the history and the
        objective — and it reads as well in this order, because "the
        catalogue is all there is" can point up at the list as easily as
        down.  The cache cost is real and small: within one mission the
        catalogue does not change between steps, so every step still
        re-renders identical bytes; only the prefix *shared across
        missions with different planes* shortens, by one section.  See
        :mod:`core.runtime.prompts` for what it says and which production
        lesson each sentence is.

        **Core memory is the fifth section and it is last.**
        It changes when the model or an operator edits it — rarer than a
        step and commoner than a release — and it is the section that has
        to be able to *mention* the tools, so it comes after the list of
        them.  With no bank the section is ``""`` and
        :func:`~core.runtime.mission.stacked` drops it, which is why a run
        without memory produces the same bytes it produced before this
        existed.
        """
        return {"role": "system", "content": stacked(
            self.personality.system_message,
            (self.personality.deferred_skills.prompt()
             if self.personality.deferred_skills is not None else ""),
            self._protocol_text(),
            "Tool catalogue:\n" + self.catalogue(),
            self._conduct_text(),
            self._core_memory(),
        )}

    def _conduct_text(self) -> str:
        """The framework's conduct, this run's override, or nothing.

        One line of logic and it is here rather than in
        :attr:`Personality.conduct` for a reason that is not style: the
        default has to be *the framework's current text*, and a dataclass
        default of :data:`~core.runtime.prompts.GOVERNED_PLANE` would
        freeze whichever string was imported when the personality was
        built.  ``None`` therefore means "ask the framework", which is
        answered here, at the moment the turn is rendered.

        Stripped through :func:`~core.runtime.mission.stacked`'s own rule
        rather than beside it — ``stacked`` strips every section — so an
        override with a stray trailing newline cannot produce a second
        prefix for what is the same text.
        """
        conduct = self.personality.conduct
        if conduct is not None:
            return conduct
        return (DEFERRED_GOVERNED_PLANE
                if self.personality.deferred_skills is not None
                else GOVERNED_PLANE)

    def _core_memory(self) -> str:
        """The bank's pinned section, or ``""`` when there is no bank.

        Read off the bank and never composed here: the policy sentence, the
        blocks and the cap they are measured against are one owner's, and a
        second rendering in this file would be a second thing to keep in
        step with the cap that refuses a write.  Never raises, for the
        reason :meth:`_objective_turn` does not.
        """
        bank = self.personality.memory
        if bank is None:
            return ""
        try:
            return bank.core() or ""
        except Exception:                       # pragma: no cover - defensive
            return ""

    def _protocol_text(self) -> str:
        """The instruction half of whichever protocol is running.

        One function so the branch that reads a reply and the sentence
        that asked for it cannot disagree: a native run told to answer in
        JSON would spend its budget writing objects nothing parses, and a
        JSON run told to call ``mission_answer`` would name a tool the
        catalogue does not list.
        """
        return (NATIVE_PROTOCOL_TEXT.strip() if self.model.native
                else PROTOCOL.strip())

    # ── keeping the conversation inside the window ──────────────────────

    @property
    def pinned(self) -> int:
        """The initial boundary through the seeded objective.

        This remains the size of :meth:`seed` for callers inspecting the
        initial prompt. :meth:`_fit` locates that objective by identity after
        seeded history is compacted; it never treats this original count as
        a license to remove the objective or pin newly appended tool output.
        """
        return 2 + len(self.personality.history)

    def _compaction_note(self, dropped_turns: int, freed_chars: int,
                         dropped_results: int = 0) -> str:
        """The default notice, plus where the dropped bytes still are.

        The generic sentence says the work was done and the paste was
        removed.  Only the runner knows the store's name, and naming it
        here is the same teaching move as
        :meth:`_say_it_is_unchanged`: the moment the model loses a result
        from the transcript is the moment to tell it that the result is
        still addressable, because a rule stated 2,000 tokens upstream in
        a persona does not survive to the turn it binds.

        *dropped_results* is how many of the dropped turns were tool round
        trips, which is the window's count and the reason the policy
        prefers them: they are the only kind of message in this
        conversation that is **also somewhere else**.  The pointer is the
        store's own index rather than a handle range, and that is
        deliberate.  Numbering the handles from the outside would mean
        counting round trips and assuming each one stored a result — and a
        refused reply is a round trip that stored nothing, so the first
        rejected tool name would slide every later handle by one and hand
        the model a confident, wrong ``r5``.  ``{tool}()`` with no handle
        lists exactly what the store holds, which cannot be wrong.
        """
        note = default_compaction_note(dropped_turns, freed_chars,
                                       dropped_results)
        if not self.plane.store_tool:
            return note + ("\n" + self.store.task.projection() if self.store.task is not None else "")
        gone = (f" The results whose text was removed here are still in that "
                f"store: call {self.plane.store_tool}() with no handle "
                "for the "
                f"list of everything this mission has stored."
                if dropped_results else "")
        return (
            f"{note} Every result of this mission is still readable: call "
            f'{self.plane.store_tool}(handle="…", path="…") with the '
            "handle you "
            f"were given when it arrived.{gone}"
            + self.results.history_pointer(self.plane.store_tool)
            + ("\n" + self.store.task.projection() if self.store.task is not None else "")
        )

    def _fit(
        self, messages: List[Dict[str, str]],
    ) -> Tuple[List[Dict[str, str]], Optional[Compaction]]:
        """``(messages to send, what was dropped or None)``.

        No window is the loop as it ran before there was one: the list
        goes out whole.
        """
        if self.model.window is None:
            return messages, None
        objective = getattr(self, "_seed_objective", None)
        boundary = next((index + 1 for index, message in enumerate(messages)
                         if message is objective), self.pinned)
        kept, compaction = self.model.window.fit(
            messages, pinned=boundary, note=self._compaction_note,
            history_start=1 if objective is not None else None,
            history_excerpt=(self.results.history_excerpt
                             if self.plane.store_tool and self.results.has_history
                             else None),
        )
        if compaction is None:
            return kept, compaction
        categories = compaction.retained_categories
        if self.plane.store_tool:
            categories += ("result_store_handles",)
        if self.store.task is not None:
            categories += ("current_task_projection",)
        compaction = replace(compaction, retained_categories=categories)
        return self._heal_native(kept), compaction

    @staticmethod
    def _heal_native(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Drop ``tool`` messages whose call is no longer in the list.

        A compaction drops oldest-first and the window already refuses to
        leave a tail starting with anything but the model's own turn, so
        this is the last edge of that rule rather than a second copy of
        it: when the tail has been cut to its floor, a result message can
        survive the call it answers.  Under the JSON protocol that is a
        stray user turn and reads oddly; under the native one it is a
        **400** — an OpenAI-shaped request may not carry a ``tool``
        message that answers no ``tool_calls`` — and a mission that dies
        of its own compaction is a worse failure than a shorter prompt.

        Here and not in :class:`~core.runtime.context_window.MissionWindow`
        because the window bounds a conversation and knows nothing about
        which protocol shaped it; what a valid request looks like belongs
        to the loop that builds one.  A list with nothing to heal comes
        back unchanged, which is every JSON-protocol run.
        """
        healed: List[Dict[str, Any]] = []
        answerable: set = set()
        for message in messages:
            role = message.get("role")
            if role == "assistant":
                answerable = {
                    str(call.get("id") or "")
                    for call in (message.get("tool_calls") or [])
                }
            elif role == "tool":
                if str(message.get("tool_call_id") or "") not in answerable:
                    continue
            elif role in ("user", "system"):
                answerable = set()
            healed.append(message)
        return healed

    # ── how far the loop may go, and who is watching it ─────────────────

    def _indices(self, start: int):
        """The step numbers this run may use.

        A ``range`` when an operator set a ceiling and an unbounded count
        when nobody did — which is the default, and is the whole of "the
        framework imposes no step budget".  ONE place decides which, so
        the ``for`` below reads the same either way and there is no second
        spelling of "unbounded" to disagree with this one.

        An unbounded run leaves the loop by answering, by being stopped,
        or by being wound up: the ``budget_exhausted`` tail after the loop
        is reachable only when there is a ceiling to exhaust.
        """
        if self.bounds.max_steps <= 0:
            return itertools.count(start)
        return range(start, self.bounds.max_steps)

    def _supervise(self, objective: str, transcript: MissionTranscript,
                   messages: List[Dict[str, Any]],
                   injected: List[str]) -> Optional[Any]:
        """Ask the supervisor about the step that just ran, and act on it.

        ``None`` — no supervisor, or nothing to say — is a step that
        proceeds exactly as it did before this existed, and a
        ``step_started`` without a ``review`` field on it.

        The one place a verdict becomes behaviour, which is why the
        verdicts are read here and nowhere else:

        * ``progressing`` does nothing at all.  It still rides the record,
          because "something looked wrong and was judged fine" is a fact a
          watcher wants and an absence cannot state;
        * ``nudge`` says the note to the model **through the same
          mechanism an operator's ``inject`` uses** and appends it to the
          same ``injected`` list, because it is the same act — somebody
          outside the conversation putting a turn in it — and a second
          field for it would be a second thing to render.  A nudge whose
          reviewer wrote no note says nothing: there is nothing to say,
          and inventing a sentence here would be this loop writing the
          review;
        * ``stuck`` asks for the best answer this run can write and marks
          the transcript ``stuck`` **now** rather than at the end.  The
          reason is true from this moment whichever way the last turn
          goes, and a cancellation or a deadline arriving during it
          overwrites it on purpose: a person who threw the switch, or a
          clock an operator set, is the truer thing to report.
        """
        if self.bounds.supervisor is None:
            return None
        review = self._look(objective, transcript)
        if review is None:
            return None
        if review.verdict == NUDGE and review.note:
            note = NUDGE_NOTE.format(signal=review.sentence(),
                                     note=review.note)
            self._say(messages, note)
            injected.append(note)
        elif review.verdict == STUCK:
            self._say(messages, WIND_UP.format(signal=review.sentence()))
            self._winding_up = True
            transcript.reason = STUCK
        return review

    def _look(self, objective: str, transcript: MissionTranscript) -> Any:
        """Ask the watcher about the step, in the dialect it understands.

        ``progress`` arrived with Phase 19 and :attr:`Bounds.supervisor` is
        **duck-typed**: what a run needs is ``look``, ``saw_call`` and
        ``saw_rejection``, and a platform's own watcher written against the
        seam as it was at v1.3.0 has ``look(objective, ledger=None)``.
        Handing that one a keyword it never declared is a ``TypeError`` out
        of a step boundary — a mission killed by a watcher that was doing
        its job, which is the harness deciding a run's fate over an
        argument name.

        So the newer question is asked, and a watcher that cannot take it
        is asked the older one instead and **remembered**: the fallback is
        latched on this run object, so the probe costs one extra call once
        rather than one a step, and the signal is simply unavailable
        for that watcher — the disable-do-not-fabricate rule
        :meth:`_cognitive_progress` obeys on the other side.

        The narrowness is deliberate: only :class:`TypeError`, and only
        here.  A watcher that raises anything else is raising it about the
        run, and this loop does not swallow that.  The cost of the
        narrowness is the corner where a watcher raises ``TypeError`` from
        *inside* its own ``look``: it is asked once more without the
        keyword, and after that once, never again.
        """
        watcher = self.bounds.supervisor
        if not self._watcher_reads_progress:
            return watcher.look(objective, ledger=transcript.usage)
        try:
            return watcher.look(objective, ledger=transcript.usage,
                                progress=self._cognitive_progress())
        except TypeError:
            self._watcher_reads_progress = False
            return watcher.look(objective, ledger=transcript.usage)

    def _cognitive_progress(self) -> Any:
        """What the run believes, for the watcher.  ``None`` without a shadow.

        ROADMAP §2.9.6's epistemic-progress signal, and the whole of its
        wiring: one read handed to
        :meth:`core.runtime.supervisor.Supervisor.look`, which compares it
        with the last few and may raise the advisory review it already
        raises for a repeated call.  Nothing is emitted, nothing is stored,
        and the supervisor gains no verdict it did not have — the cognitive
        layer steers by being *read*, never by holding anything up.

        Read **here**, at the same boundary
        :meth:`_close_cognitive_step` has already flushed at, so the read
        appends no kernel event; ``None`` on every run with ``--cognition``
        off, which is one ``is not None`` per step, exactly as the
        compiled block costs.

        **Asked for, not assumed.**  :attr:`Store.cognition` is duck-typed
        on purpose — the loop holds the fact that there is one and not its
        type — so a shadow written against the three methods this loop used
        to call is a shadow that predates this one, and the honest reading
        of it is *no reading* rather than an ``AttributeError`` out of a
        mission's step boundary.  It is the same failure isolation
        :meth:`core.runtime.cognition.ShadowCognition.progress` states from
        the other side, at the one place a stand-in can differ from the
        real thing: the signal goes quiet, the supervisor keeps its four
        mechanical ones, and the mission never learns.

        **And the call is inside the guard, not only the lookup.**  The
        shipped shadow's ``progress`` never raises — it is a ``try`` all
        the way down and answers ``None`` for every reason there is not to
        have a reading — but that is a property of *that* implementation
        and this attribute holds anybody's.  A stand-in whose reading
        raises is the same event as a stand-in that has no reading at all,
        and both of them are a mission that keeps running: the one thing
        this layer may never do is end a run, and raising out of a step
        boundary is the loudest way there is to do it.
        """
        read = getattr(self.store.cognition, "progress", None)
        if not callable(read):
            return None
        try:
            return read()
        except Exception:                       # noqa: BLE001 - the point
            return None

    def _receipt_seq(self, handle: str) -> str:
        """What names this receipt inside this run, for the shadow.

        The handle (``r3``) is the run's own sequence number for a result
        and the one a model can quote at ``mission_result`` — and it is
        **only unambiguous inside one store**.  A staged turn has one store
        per stage, so its first stage's ``r1`` and its second stage's
        ``r1`` are two different receipts, and a shadow that called them
        one entity would report the two as contradicting each other about
        every field where two honest results differ.  So a branch is part
        of the name, exactly as it is part of every record those stages
        emit.  Unbranched — a mission with no children, which is most of
        them — the name is the handle and nothing else.

        Stable across ``--resume`` for the reason the handle is: a resumed
        run re-records the recorded results into its store in the same
        order (:func:`core.runtime.resume._replay_result`), so ``r3`` is
        the same receipt in the resumed process as in the first one.
        """
        branch = self.plane.store_branch
        return f"{branch}.{handle}" if branch else handle

    def _close_cognitive_step(self) -> None:
        """Tell the shadow the step is over, if there is one.

        Two lines, and a method rather than two copies of them, because the
        two callers are the two ends of a step: the top of the next
        iteration, and the ``finally`` that is the last step's only
        boundary.  A run with ``--cognition`` off has no shadow and this is
        a single ``is not None`` on every step — which is the whole cost of
        the feature to a run that did not ask for it.
        """
        shadow = self.store.cognition
        if shadow is not None:
            shadow.close_step()

    def _compile_context(self, messages: List[Dict[str, Any]]) -> None:
        """Replace this run's compiled-context block, in place.

        ``--compiled-context`` (ROADMAP §2.9.5, Phase 18).  One block per
        step: the previous step's is taken out and the new one appended, so
        the conversation carries **one live view** of the problem rather
        than a log of every view it has ever had.  A run without the flag
        gets ``""`` back from the shadow and this is one string test on
        every step — the same cost ``--cognition`` off already pays at
        :meth:`_close_cognitive_step`.

        **Where it goes, and why here.**  Last, after the transcript and
        after everything anybody says at this boundary — an operator's
        ``inject``, the supervisor's note, a plane-changed sentence — and
        immediately before :meth:`_fit` and the ask.  Two reasons, and they
        point the same way:

        * **Recency is the lever this harness measured.**  The reference
          20B followed conduct roughly half the time from the middle of a
          prompt and reliably from the end of it, which is why the conduct
          moved below the catalogue (see :meth:`system_turn`).  The view is
          the most volatile thing in the request — it is different every
          step by construction — so it is exactly what §2.9.5 means by a
          *volatile suffix* beside a stable prefix.
        * **The pinned prefix is untouched.**  Persona, protocol, catalogue
          and conduct are :meth:`seed`'s and they do not move, so the
          longest byte-stable prefix a served endpoint can cache is the
          prefix it was before this feature existed.  A view rendered up
          there would move the cache on every single step, which is the one
          way to make that arrangement worth nothing.

        It goes after the operator and the supervisor rather than before
        them because it is **state, not an instruction**: it asks for
        nothing, so it displaces nobody's last word, and the person who
        spoke at this boundary is still the last *instruction* the model
        reads.

        Before :meth:`_fit` and not after, so the block is inside the
        window the mission is bounded to.  A block appended past the fit
        would be a request larger than the window said it was — and
        :class:`~core.runtime.context_window.MissionWindow` stays the one
        owner of what fits, which is the whole reason this does not do any
        measuring of its own.

        The old message is removed **by identity**, not by matching its
        text: an operator who injects a paragraph that happens to begin
        like a view would otherwise have it silently deleted, and a
        compaction that already evicted the block leaves this a no-op,
        which is what it should be.

        **One block per run object, compiled from one store.**  A child of
        a staged turn has its own :class:`Run` and therefore its own
        handle, and it shares its parent's :class:`Store` — so each stage's
        conversation carries exactly one view, and every one of them is a
        rendering of the *same* belief.  That is the kernel's single-writer
        rule read from the other end: five stages do not hold five
        opinions, they hold one, and the block each is shown is that one as
        of its own step.  The turn that composes a staged *answer* is the
        exception and it is deliberate — see
        :meth:`core.runtime.swarm.SwarmRunner._synthesis_messages`, which
        argues the silence and names what would revisit it.
        """
        if self._compiled is not None:
            for position, message in enumerate(messages):
                if message is self._compiled:
                    del messages[position]
                    break
            self._compiled = None
        shadow = self.store.cognition
        if shadow is None:
            return
        block = shadow.compiled_block()
        if not block:
            return
        # A plain `user` turn, which is what the other two speakers at this
        # boundary use and the shape both protocols take here: under the
        # native protocol a `user` turn between two `tool` messages is a
        # 400 and one after all of them is not, and this is after all of
        # them — see `_steer`, which appends the same way for the same
        # reason.
        message = {"role": "user", "content": block}
        messages.append(message)
        self._compiled = message

    def _reject(self, index: int, problem: str, **fields: Any) -> None:
        """One rejected reply: on the stream, and in front of the watcher.

        Both halves in one method because there are five places a reply can
        be refused and five places to forget the second half of it — and a
        supervisor shown four rejections out of five is counting a pattern
        it cannot see the whole of.  The record is byte for byte the one
        this loop always emitted.
        """
        self.observer.emit(REPLY_REJECTED, index=index, problem=problem,
                           **fields)
        if self.bounds.supervisor is not None:
            self.bounds.supervisor.saw_rejection()

    # ── the loop ────────────────────────────────────────────────────────

    def run(self, objective: str,
            resumption: Optional[Any] = None) -> MissionTranscript:
        """:meth:`arun`, run to completion.  **This method is the wrapper.**

        Every caller this package has is synchronous — ``judais --mission``,
        :class:`~core.runtime.mission.MissionRunner`, the staged path, a
        library caller with a script — and none of them had to learn a new
        word when the loop became a coroutine.  What they call is this,
        and this is a policy about event loops and nothing else: it makes
        no decision about the mission, emits no record, and holds no state.
        The loop is :meth:`arun`.

        **The policy, in two cases.**  Called from a thread with no event
        loop running — which is every caller in this repository — the
        coroutine gets a fresh loop of its own through :func:`asyncio.run`,
        and that loop is closed when the run ends.  Called from *inside* a
        running loop, it goes to a worker thread with a fresh loop of its
        own and this thread blocks on the result: a caller that asked a
        blocking question is answered, rather than deadlocked on a loop it
        is itself standing in the way of.  See :func:`_to_completion`,
        which is where that costs a paragraph.

        A child run is the case that must not take the second path, and it
        does not: a parent inside :meth:`arun` awaits ``child.arun(...)``
        directly — that is what the parallel-children lane will hand to
        :func:`asyncio.gather` — so no child of a running loop opens a
        second one.
        """
        return _to_completion(self.arun(objective, resumption))

    @contextmanager
    def history_scope(self, resumption: Optional[Any]) -> Iterator[None]:
        """A resumed seed is temporary, including registration/finalizer errors."""
        original = self.personality.history
        restored = getattr(resumption, "history", None)
        try:
            if restored is not None:
                self.personality = replace(self.personality, history=restored)
            yield
        finally:
            if restored is not None:
                self.personality = replace(self.personality, history=original)

    def checkpoint_history(self) -> None:
        """The root turn checkpoints its seed before announcing/model calls."""
        self._history_checkpoint_expected = bool(
            self.personality.history and self.store.runs is not None and self.store.run_id)
        if not self._history_checkpoint_expected:
            return
        from core.runtime.history_checkpoint import save as save_history
        try:
            save_history(self.store.runs, self.store.run_id, self.personality.history)
        except Exception:
            print("[run] Conversation history checkpoint unavailable; "
                  "this run retains history in memory only.", file=sys.stderr)

    async def arun(self, objective: str,
                   resumption: Optional[Any] = None) -> MissionTranscript:
        """Run with exception-safe restoration of a resumed conversation seed."""
        with self.history_scope(resumption):
            return await self._arun(objective, resumption)

    async def _arun(self, objective: str,
                   resumption: Optional[Any] = None) -> MissionTranscript:
        """Run the mission, or carry a recorded one on from where it stopped.

        **This is the loop.**  :meth:`run` is this method run to
        completion and is what everything in this package calls; the
        awaits are here, and there are five of them:

        * **the model call** — :meth:`_model_reply`, on a worker thread;
        * **each frame of a streamed reply** — inside that call, so
          ``answer_delta`` is emitted as the answer decodes;
        * **each dispatch** — :meth:`_dispatch`, on a worker thread,
          because a tool is a subprocess or a server and neither is quick;
        * **a gate's wait for a decision** — :meth:`_gate`, which awaits
          the control channel rather than sleeping on it;
        * **the verdict on an answer** — :meth:`_verdict`, which may ask a
          critic, which is another endpoint.

        Every one of them is a point this loop already stopped at.  A
        control command is still taken at the step boundary and at a call
        boundary and nowhere else; a stop is still asked about at the same
        two places; the records are the same records in the same order.

        *resumption* is a :class:`core.runtime.resume.Resumption` — the
        recorded stream read back into this loop's own state — and ``None``
        is every run that starts cold, which is the shape this method had
        before resuming existed.  Duck-typed rather than imported, because
        :mod:`core.runtime.resume` imports *this* module for
        :class:`MissionStep` and a type annotation is not worth a cycle.

        **A resumed run does not emit a second ``mission_started``.**  It is
        the same mission: one objective, one catalogue, one id, one log.  A
        consumer reading the whole log of a run that was resumed twice would
        otherwise find three openings for one mission and render three, and
        a follower holding a cursor sees only the new records anyway, so the
        opening would be a frame it never receives.  What it does receive is
        the next ``step_started``, and that is where the resumption is
        stated — see :meth:`Resumption.as_record
        <core.runtime.resume.Resumption.as_record>`.
        """
        # Through `Bounds.begin`, which is the one owner of "a run's clock
        # starts here" — the first start wins, so a sub-mission of a staged
        # run does not rewind the clock its parent already wound. What comes
        # back is the instant the MISSION began, which is a parent's when a
        # parent handed one down.
        started = self.bounds.begin()
        if self._initial_personality.deferred_skills is not None:
            self.personality = replace(
                self._initial_personality,
                history=self.personality.history,
                deferred_skills=self._initial_personality.deferred_skills.clone())
        if self._started_at is None:
            self._started_at = started
        # Per run and not per runner: a runner used twice must not open its
        # second run already winding up from the first one's verdict.
        self._winding_up = False
        self._repairing = False
        # And the draft, for the same reason: a runner used twice must not
        # deliver the first run's abandoned answer as the second's.
        self._draft = ""
        # And the compiled block it was holding: a message from the first
        # run's list can never be in the second's, so the handle to it is a
        # reference to a conversation that is over.
        self._compiled = None
        offered = self.offered
        transcript = MissionTranscript(
            objective=objective, catalogue=list(offered),
            # A ledger the caller handed in is shared and must not be
            # reset here; without one, a fresh ledger per run, so a second
            # `run` on the same runner does not report the first one's
            # tokens.
            usage=self.model.ledger if self.model.ledger is not None
            else Ledger(),
        )
        if resumption is None:
            self.results.clear()
            self.results.remember_history(self.personality.history)
            if not isinstance(self.observer, _Branch):
                self.checkpoint_history()
        else:
            # Adopted, not copied into: the handles the model was given
            # earlier in this run (`r1`, `r2`) have to keep addressing the
            # same results, and a store rebuilt beside the runner's own
            # would mean `mission_result` reads one and the grounding
            # validator reads the other.
            self.results = resumption.store
            transcript.steps.extend(resumption.steps)
        if self.store.task is not None and not isinstance(self.observer, _Branch):
            self.store.task.begin(objective, self.results, runs=self.store.runs,
                                  run_id=self.store.run_id, resume=resumption is not None)
        elif self.store.task is not None:
            self.store.task.import_sources(self.results)
        registered = self._register_store()
        # Beside the store tool and before the baseline below, so the two
        # memory tools are never read as a plane that grew under the run.
        remembered = []
        selected_tool = ""
        task_registered = False
        try:
            remembered = self._register_memory()
            selected_tool = self._register_skill_selector()
            if self.store.task is not None:
                self.store.task.acquire(self.plane.bus)
                task_registered = True
                if self.plane.plane_changed is not None:
                    self.plane.plane_changed(self.offered)
        except Exception:
            if task_registered and self.store.task is not None:
                self.store.task.release(self.plane.bus)
            if selected_tool:
                self.plane.bus.unregister(selected_tool)
            for name in remembered:
                self.plane.bus.unregister(name)
            if registered:
                self.plane.close_store()
            raise
        # The baseline for "the plane grew", taken AFTER the store tool is on
        # the bus so the mission's own descriptor is never read as an
        # arrival. Everything registered at this instant — every local tool
        # the closed set left out included — is what this run was offered a
        # subset of, and only what appears later is ever put to `admits`.
        self._baseline = set(self.plane.registered() or ())
        self._pending = []
        # `history` is a count, not the turns: a watcher needs to tell a
        # seeded conversation from a cold start, and the turns themselves
        # already travelled once — TAIPAN holds the thread it sent.
        # `schema_version` first and on the FIRST record, so a consumer that
        # is going to refuse this stream refuses it before it has rendered
        # anything from it. See `core.runtime.contract`.
        # `sandbox` is the word the bus's actual runner answers to — `bwrap`
        # or `none` — so a consumer learns from the opening frame whether the
        # tool subprocesses this mission runs are isolated, without inferring
        # it from the host. One owner: the bus derives it from the installed
        # sandbox, and the staged path reads the same property.
        # `audit_ref` names the file every dispatch below is being written
        # to, and `None` says there is no such file because somebody turned
        # auditing off in as many words. A consumer that finds no audit log
        # and no field cannot tell that from a harness that failed to open
        # one.
        if resumption is None:
            self.observer.emit(MISSION_STARTED, **self.opening(objective))
        try:
            if resumption is not None and self.personality.deferred_skills is not None:
                self._restore_skill_selection(resumption.steps)
            finished = await self._loop(objective, transcript, resumption)
            # After the answer is settled and before `mission_finished`
            # goes out, which is the only moment a reflection can read a
            # finished run and still be part of it. It emits no record and
            # cannot fail the run — see `_reflect`.
            await self._reflect(finished)
            return finished
        except asyncio.CancelledError:
            # Somebody holding this task cancelled it, and the await it was
            # sitting on raised. Caught, and the run ends the way a run
            # stopped by a person has always ended: the same outcome, the
            # same `reason`, and the `finally` below writing the same
            # `mission_finished`. Not re-raised, and that is the decision:
            # a caller of `run` would otherwise get an exception where the
            # exit contract promises a transcript, and a watcher would get
            # a stream that stops mid-mission — which is the state
            # `mission_finished` exists so that nobody is ever left in.
            #
            # A cancellation caught here does NOT stop a model call that is
            # already on a worker thread; nothing can, short of the
            # backend's own timeout. What it stops is this loop waiting for
            # it, which is what the person asked for.
            return self._stopped(transcript, self.bounds.cancelled_stop())
        finally:
            # The last step has no next boundary to be closed at, and every
            # way this loop ends — an answer, a stop, a cancellation, an
            # exception — arrives here. Before the records below rather than
            # after, so a reader who has `mission_finished` has the whole
            # reasoning log that produced it.
            self._close_cognitive_step()
            if registered:
                # This branch's store goes; the descriptor goes with the
                # LAST branch holding it. Nothing is left on the bus for
                # the same reason nothing ever was — it outlives the run.
                self.plane.close_store()
            # Only what THIS run put there — a sub-mission that found its
            # parent's registration already in place registered nothing and
            # withdraws nothing, so the turn it is a step of keeps its
            # memory tools.
            for name in remembered:
                self.plane.bus.unregister(name)
            if selected_tool:
                self.plane.bus.unregister(selected_tool)
            if task_registered and self.store.task is not None:
                self.store.task.release(self.plane.bus)
            # Nothing to withdraw from `bus.audit_context` any more, and
            # that is the point of `step` riding the dispatch: a column
            # that is a parameter of the call cannot be left behind on a
            # shared bus to stamp the next chat turn with this mission's
            # last index. See `_dispatch`.
            #
            # In `finally` so that a mission killed by an exception still tells
            # the watcher the mission is over. A stream that just stops is
            # indistinguishable from an agent that is thinking, and a pane
            # showing a spinner forever is the state an analyst cannot leave.
            # Through `_finished_record` and not by hand, because the staged
            # path emits this record too and a second hand-listing is how the
            # swarm's `grounding` came to carry six of ten fields.
            # `usage` is the run's totals and is ABSENT when no provider
            # reported anything — not three zeros.
            task_summary = self.finish_task(transcript)
            self.observer.emit(MISSION_FINISHED, **_finished_record(
                outcome=transcript.outcome,
                steps=len(transcript.steps),
                max_steps=self.bounds.max_steps,
                budget=transcript.budget,
                reason=transcript.reason,
                usage=transcript.usage.as_record(self.model.rate),
                telemetry=transcript.usage.telemetry_record(),
                started_at=self._started_at,
                stopped_with_draft=transcript.delivered_draft), **task_summary)

    def compose_task_answer(self, answer: str) -> str:
        """Prepare source-bound items before the existing grounding owner."""
        if self.store.task is None or getattr(self.observer, "_stage", False):
            return answer
        return self.store.task.compose_answer(answer)

    def finish_task(self, transcript: MissionTranscript) -> Dict[str, Any]:
        if self.store.task is None or getattr(self.observer, "_stage", False):
            return {}
        self.store.task.finish(transcript.outcome, transcript.answer or "")
        return {"task_state": self.store.task.summary()}

    def _register_skill_selector(self) -> str:
        library = self.personality.deferred_skills
        if library is None:
            return ""
        if library.tool_name in (self.plane.registered() or ()):
            raise ValueError("the skill selection tool name is already registered")
        self.plane.bus.register(library.descriptor(), self._select_skills)
        try:
            if len(library.active) > 1:
                # A remembered selection was measured on another turn, perhaps
                # against another window or by a harness that did not measure.
                fresh = library.clone()
                fresh.active = fresh.used = ()
                library = self._expose_fitting(fresh, library)
            if library.active:
                # Rebuild checks from today's manifests and plane, never from
                # persisted permissions or a previous run's validator.
                self.personality = replace(
                    self.personality, grounding=library.grounding(self.offered),
                    critic=library.critic if library.needs_critic() else None)
            if self.plane.plane_changed is not None:
                self.plane.plane_changed(self.offered)
        except Exception:
            self.plane.bus.unregister(library.tool_name)
            raise
        return library.tool_name

    def _restore_skill_selection(self, steps: Sequence[Any]) -> None:
        """Rebuild exposure and obligations from completed selector receipts."""
        name = self.personality.deferred_skills.tool_name
        for step in steps:
            for call in (step.calls or [step]):
                if call.tool != name or call.exit_code != 0:
                    continue
                try:
                    result = json.loads(call.output)
                except (TypeError, ValueError):
                    raise ValueError("cannot restore the recorded skill selection") from None
                if not isinstance(result, dict) or "selected" not in result:
                    # A refused selector call is a normal error response, not
                    # a transition; a forged argument never acquires authority.
                    continue
                restored = self._select_skills(skills=result["selected"])
                if "error" in restored:
                    raise ValueError("recorded skills are not configured for this resume")

    def _select_skills(self, skills: Any = None, **unexpected: Any) -> dict:
        """Change exposure atomically; retain the original governance ceiling.

        A selection larger than :data:`SKILL_WINDOW_SHARE` of the window loads
        in the order it was named, as far as it fits. Skill text and tool
        schemas sit in the pinned prefix, which compaction may not touch, so
        an unbounded selection is a request the endpoint can only refuse, on
        this step and on every later turn that remembers the selection.
        """
        if unexpected:
            return {"error": "select_skills accepts only configured skill IDs"}
        previous, before = self.personality, self.offered
        base = previous.deferred_skills
        try:
            requested = base.clone()
            requested.select(skills)
            candidate = self._expose_fitting(base, requested)
        except (ValueError, TypeError):
            self._expose(previous)
            return {"error": "skills must be a list of configured skill IDs"}
        except Exception:
            self.personality = previous
            raise
        after = self.offered
        self._pending.extend([f"-{name}" for name in before if name not in after]
                             + [f"+{name}" for name in after if name not in before]
                             + ["skill instructions updated"])
        result = {"selected": list(candidate.active), "available_tools": after,
                  "authority_changed": False}
        left = [name for name in requested.active if name not in candidate.active]
        if left:
            result["not_loaded"] = left
            result["note"] = (
                "The skills in not_loaded do not fit beside the selected ones. "
                "Work with the selected skills first. If one in not_loaded is "
                "still needed, select it alone afterwards. If the question can "
                "be answered without them, answer it now.")
        return result

    def _expose(self, personality: Personality) -> None:
        self.personality = personality
        if self.plane.plane_changed is not None:
            self.plane.plane_changed(self.offered)

    def _with_skills(self, candidate: Any) -> Personality:
        names = [name for name in self.plane.offered if candidate.exposes(name)]
        grounding = candidate.grounding([*names, candidate.tool_name,
                                         self.plane.store_tool])
        return replace(
            self.personality, deferred_skills=candidate, grounding=grounding,
            critic=candidate.critic if candidate.needs_critic() else None)

    def _expose_fitting(self, base: Any, requested: Any) -> Any:
        """Expose *requested*, or the longest in-order part of it that fits.

        Each attempt starts from *base*, so a skill that was never loaded
        leaves no evidence obligation behind. The first skill always loads:
        a selection that silently loaded nothing would loop.
        """
        self._expose(self._with_skills(requested))
        if len(requested.active) < 2 or self._skills_fit():
            return requested
        kept: List[str] = []
        for name in requested.active:
            trial = base.clone()
            trial.select([*kept, name])
            self._expose(self._with_skills(trial))
            if not kept or self._skills_fit():
                kept.append(name)
        chosen = base.clone()
        chosen.select(kept)
        self._expose(self._with_skills(chosen))
        return chosen

    def _skills_fit(self) -> bool:
        """Whether the pinned prefix leaves the conversation its share."""
        window = self.model.window
        if window is None or window.limit_tokens <= 0:
            return True
        prefix = window.estimate([self.system_turn()]) + window.request_overhead()
        return prefix <= int(window.limit_tokens * SKILL_WINDOW_SHARE)

    def _register_store(self) -> str:
        """Put the result store on the bus for the length of this run.

        Registered and withdrawn rather than left there: the store holds
        one mission's results, and a descriptor that outlived the run
        would offer the next one a handle into the previous one's
        governed material.  It goes through the bus like everything else
        so the audit log records a read of it.

        Through the plane, which is where "one descriptor, several
        children's stores" is decided.  A run with no children is the same
        act it always was — one store, one registration, refused if the
        name is taken — and a child of a turn publishes its store under
        the branch it is, so two of them may run at once.  See
        :meth:`ToolPlane.open_store` and
        :class:`~core.runtime.results.BranchedStores`.
        """
        return self.plane.open_store(self.results)

    def _register_memory(self) -> List[str]:
        """Put the bank's two tools on the bus for this run.  What was added.

        Through the bus like everything else, which is the whole governance
        claim of this tier: a recall is capability-checked against
        ``memory.read`` (SAFE), a write against ``memory.write`` (DEV),
        both are written to the audit log, and the result of a recall is an
        ordinary ``tool_result`` — so a note the model quotes is evidence
        the grounding validator can find, and nothing on the wire is new.

        The run id goes down with the registration because a block the
        model writes has to carry the run it was learned in; the bank
        stamps it so the model cannot get it wrong.

        Returns the names **this call** registered, which is what the
        ``finally`` withdraws.  A child run whose parent already registered
        them gets an empty list and takes nothing away.
        """
        bank = self.personality.memory
        if bank is None:
            return []
        return list(bank.register_on(self.plane.bus,
                                     run_id=self.store.run_id))

    async def _reflect(self, transcript: MissionTranscript) -> None:
        """Distil what this run learned, if anything, into the bank.

        One model call, on a worker thread, after the answer is settled and
        before ``mission_finished`` — and **only on a run that answered**.
        A mission that ran out of steps or was cancelled has an opinion
        about nothing: the lesson of an unfinished run is usually "the
        endpoint was slow", and a bank that recorded it would rank that
        above the work.

        A run wound up ``stuck`` is that kind of run wearing a finished
        outcome, so it is excluded by ``reason`` rather than by outcome:
        the supervisor judged it to be repeating itself, it was asked for
        its best answer with what it had, and it wrote one.  That is a
        transcript worth keeping and not a lesson worth learning.

        It emits **no record**.  A reflection is not something the mission
        did — it is the harness reading the mission afterwards — and a
        consumer that had to learn a new event to keep rendering a stream
        correctly would be paying for a feature it did not ask for.  What
        the call cost is not invisible, though: it is folded into the run's
        ledger through :meth:`Model.spend`, so ``mission_finished.usage``
        is the truth about what the run spent.

        **It cannot fail the run.**  Everything inside is caught: a
        reflection that raises after a mission has answered would turn a
        good run into a traceback, which is a memory system making the
        harness worse than not having one.
        """
        bank = self.personality.memory
        if bank is None or self.model.plain is None:
            return
        if transcript.outcome not in ("answered", "answered_with_caveat"):
            return
        if transcript.reason == STUCK:
            # A wind-up answer is not an answer the run reached, it is the
            # best thing it could write when the supervisor judged it to be
            # going in circles — and the outcome is `answered` because the
            # model wrote SOMETHING, not because the mission got anywhere.
            # Distilled into the bank it becomes a lesson learned from a
            # stall, ranked beside lessons learned from work, and offered
            # back to the next run on the same subject. The same argument
            # this method already makes about a cancelled or exhausted run,
            # applied to the one unfinished ending that wears a finished
            # outcome.
            return
        try:
            await asyncio.to_thread(
                bank.reflect,
                objective=transcript.objective,
                answer=transcript.answer or "",
                evidence="\n".join(self.results.evidence_texts()),
                ask=self.model.plain,
                run_id=self.store.run_id,
                sources=[f"{self.store.run_id}/{step.index}"
                         for step in transcript.steps if step.tool][:3],
            )
        except Exception:                       # pragma: no cover - defensive
            return
        # The reflection's own tokens, on the run's ledger. Read here for
        # the reason every other call's are read immediately after it: the
        # side channel holds the LAST call's usage and the next call clears
        # it, so an unread call is a call the invoice never sees.
        self.model.spend(transcript.usage)

    async def _loop(
        self, objective: str, transcript: MissionTranscript,
        resumption: Optional[Any] = None,
    ) -> MissionTranscript:
        messages = self.seed(objective)
        repairs = 0
        start = 0
        # Carried on the FIRST `step_started` of the resumed stretch and no
        # other, exactly as the swarm's `plan` is: a field an event declares
        # is a field a consumer has a sentence for, and one that arrived on
        # every step would be a fact restated rather than a resumption
        # announced.
        opening: Dict[str, Any] = {}

        if resumption is not None:
            # The seed uses current persona/catalogue but checkpointed history
            # when available. A run resumed
            # against a server that has since grown a tool must be told
            # about the tool. Everything the loop itself appended is the
            # tail, and that is the half the log can give back.
            messages.extend(dict(turn) for turn in resumption.tail)
            if getattr(resumption, "history_notice", ""):
                messages.append({"role": "user", "content": resumption.history_notice})
            repairs = resumption.repairs
            start = resumption.next_index
            opening = {"resumed": resumption.as_record()}

        # How many times this run has been handed an empty reply. The only
        # thing the loop asks a model to do over now, and it does so once.
        empty_replies = 0
        output_retried = False
        continuation = AnswerContinuation()

        # Unbounded unless an operator asked for a ceiling — see `_indices`.
        # When they did, `self.bounds.max_steps` is the TOTAL for the run
        # and not
        # an allowance for this process (see `Recorded.total_steps`, which
        # is where the caller works out what that total is), so a resumed
        # run whose recorded steps already met it runs no steps and ends
        # `budget_exhausted`, which is the truth about it.
        for index in self._indices(start):
            # The step that just ended is the shadow's unit of work: one
            # `derive` over everything the last step harvested, then the
            # events that produced go on the disk. Here because this is the
            # only line every continuing path comes back through — a parse
            # error, a refused tool, a dispatch, a grounding repair — and
            # the last step's boundary is the `finally` in `arun`, which is
            # the only other caller. Idempotent, so the two cannot double
            # anything: see `ShadowCognition.close_step`.
            self._close_cognitive_step()
            # The wind-up turn has been asked and did not answer. Ending
            # here rather than inside the turn keeps every path a turn can
            # take — a parse error, a refused tool, a dispatch — exactly as
            # it was; what a wind-up changes is that there is no turn after
            # it. A grounding repair is the one continuation that is not a
            # further attempt at the mission, so it is allowed through.
            if self._winding_up and not self._repairing:
                transcript.outcome = "incomplete"
                return self._with_draft(transcript)
            self._repairing = False
            # Between steps AND before the model call, which in this loop
            # is one point: every path that continues — a parse error, a
            # refused tool, a grounding repair — comes back through here,
            # so a run cannot spend a repair turn past its deadline.
            stop = self.bounds.stop()
            if stop is not None:
                stopped = self._stopped(transcript, stop)
                return self._with_draft(stopped) if continuation.text and stop[2] != CANCELLED else stopped
            # Looked at again here, and not only after the dispatch that
            # caused it: the bridge re-lists on ITS OWN THREAD when a server
            # notifies, so the registration can land a few milliseconds
            # after the call that triggered it returned. Asking once more at
            # the boundary is what makes the model TOLD about a new tool
            # rather than left to name it and find out — measured on the
            # stub plane, where `add_a_tool` can and does return before the
            # re-list has completed.
            #
            # `resync=True`, and this is the only step-boundary call that
            # takes it: asking the bridge's cache a second time still loses
            # the race half the time (EVAL.md §12), so the boundary PULLS —
            # a bounded, synchronous `tools/list` before the reconciliation
            # reads the registry. What the catalogue on the next
            # `step_started` says is then the plane at this boundary, every
            # time, rather than the plane as of whenever a notification
            # happened to arrive.
            self._relearn_the_plane(resync=True)
            # The step boundary is where a changed plane is ANNOUNCED — the
            # change itself was noticed at the dispatch that caused it. Here
            # rather than there because both halves of the announcement are
            # about the next model call: the system turn is re-rendered from
            # the new catalogue, and the note goes at the END of the
            # conversation, after every tool message the last turn produced.
            # Under the native protocol a `user` turn dropped between two
            # `tool` messages is a 400, and one after all of them is not.
            changed = self._plane_news()
            if changed:
                messages[0] = self.system_turn()
                self._say(messages,
                          PLANE_CHANGED.format(changes=", ".join(changed)))
            # Immediately before the ask and after the stop check, which is
            # the one moment an operator's instruction can reach the model
            # without arriving in the middle of a decision it had already
            # made. A cancellation sent on the same channel was applied by
            # the channel's own thread and was caught by `_stop` above.
            injected = self._steer(messages)
            # After the operator and before the ask, at the same boundary
            # and for the same reason: the supervisor's note is somebody
            # outside the conversation speaking into it, and the one moment
            # that is safe is the one where the model has finished a turn
            # and not begun the next. It goes after `_steer` so that an
            # operator who spoke on the same boundary is heard first — a
            # person outranks a watcher.
            review = self._supervise(objective, transcript, messages,
                                     injected)
            # LAST before the fit and the ask, and the one place a step's
            # model input gains the runtime's own view of the problem. The
            # step that just ended has been closed above, so the state this
            # compiles from is everything that has been derived — and the
            # previous step's block comes out as this one goes in, so the
            # conversation carries one view and not a log of them. See
            # `_compile_context` for why it rides here and nowhere else.
            self._compile_context(messages)
            # Before the ask, not after the reply: what is compacted is
            # what this step is about to send, and a watcher told about it
            # afterwards has already rendered the turn it applied to.
            messages, compacted = self._fit(messages)
            request = None
            capture = SideChannels()
            if self.model.window is not None:
                previous = transcript.usage.latest_request
                request = transcript.usage.begin_request(
                    run_id=self.run_id, branch=self.observer.name, index=index,
                    budget=self.model.window.request_budget(messages),
                    compaction=compacted.as_record() if compacted is not None else None,
                    context=RequestContext(
                        phase="continuation" if continuation.text else "mission",
                        parent_request_id=(previous["request_id"]
                                           if continuation.text and previous else None),
                        parent_call_id=(previous.get("call_id")
                                        if continuation.text and previous else None)))
            # `catalogue` on the steps where it CHANGED and no other, so a
            # watcher that has never heard of the field reads the stream it
            # always read, and one that has can tell the plane it is looking
            # at from the one the opening frame named. The whole new list,
            # not a delta: a consumer holding a set should be able to
            # replace it rather than apply arithmetic to it.
            self.observer.emit(STEP_STARTED, index=index, **opening,
                       **({"catalogue": self.offered} if changed else {}),
                       **({"injected": injected} if injected else {}),
                       # On the step that FOLLOWS a review turn and no
                       # other, exactly as `compacted` is on the step whose
                       # conversation was shortened: the field is the record
                       # that a review happened, and one that arrived every
                       # step would be a state restated rather than an event
                       # announced.
                       **({"review": review.as_record()}
                          if review is not None else {}),
                       **({"compacted": compacted.as_record()}
                          if compacted is not None else {}))
            opening = {}
            try:
                reply, capture = await self._model_reply(messages, index, capture)
            except BaseException as error:
                if request is not None:
                    transcript.usage.end_request(
                        request, status="cancelled" if isinstance(error, asyncio.CancelledError) else "failed",
                        capture=capture, failure=error)
                if continuation.text and isinstance(error, Exception):
                    transcript.outcome = "incomplete"
                    problem = "The continuation request failed; the partial answer was retained."
                    transcript.steps.append(MissionStep(index=index, raw_reply="", error=problem))
                    self._reject(index, problem)
                    return self._with_draft(transcript)
                raise
            # Read here and used below: whichever record this step emits
            # carries the cost of the call that produced it. Off the
            # capture the call itself filled, and not off the client's
            # `last_usage` — that slot is shared by every child of this
            # run, and a sibling finishing between the reply and this line
            # used to bill one child for the other's call.
            spent = self.model.spend(transcript.usage, capture)
            if request is not None:
                transcript.usage.end_request(request, status="returned", usage_reported=bool(spent), capture=capture)
            step = MissionStep(index=index, raw_reply=reply)

            usage = spent.get("usage", {})
            finish = truncation_of(usage.get("finish_reason"))
            if (finish and not continuation.text and not reply.strip()
                    and not self._read_tool_calls(index, capture)):
                raised = None
                if (not output_retried and self.model.window is not None
                        and self.model.recover_output_budget is not None):
                    raised = self.model.recover_output_budget(usage)
                    if raised is not None:
                        self.model.window.reserve_output_tokens(raised)
                        output_retried = True
                problem = (
                    "The model exhausted its output-token budget before producing "
                    "an answer or tool call "
                    f"(finish_reason={finish}, completion_tokens="
                    f"{usage.get('completion_tokens', 'unreported')}).")
                if raised is not None:
                    problem += (f" Retrying once with {raised} output tokens; "
                                "input context will be fitted to the larger reserve.")
                else:
                    problem += " No further automatic retry; this is not a JSON-format error."
                step.error = problem
                transcript.steps.append(step)
                self._reject(index, problem, **spent)
                if raised is None:
                    transcript.outcome = "incomplete"
                    return self._with_draft(transcript)
                messages.append({"role": "user", "content": problem +
                                 " Keep reasoning brief and provide the answer or next tool call."})
                continue

            if finish or continuation.text:
                calls = self._read_tool_calls(index, capture)
                fragment = answer_fragment(reply, calls)
                changed = continuation.append(fragment) if fragment else False
                if continuation.text:
                    self._draft = transcript.draft = continuation.text
                if not finish and changed:
                    messages.append(self._assistant_turn(reply, calls))
                    answer = continuation.text
                    continuation = AnswerContinuation()
                    done, repairs = await self._answered(
                        answer, index, step, spent, messages, transcript, repairs,
                        call_id=calls[0]["id"] if calls else "")
                    if done is not None:
                        return done
                    continue
                problem = (
                    "The output-token limit interrupted the answer; usable text was retained."
                    if finish and changed else
                    "The answer continuation produced no usable new text; no tool action was executed.")
                step.error = problem
                transcript.steps.append(step)
                self._reject(index, problem, **spent)
                if not changed or continuation.attempts >= continuation.maximum:
                    transcript.outcome = "incomplete"
                    return self._with_draft(transcript)
                if (not output_retried and self.model.window is not None
                        and self.model.recover_output_budget is not None):
                    raised = self.model.recover_output_budget(usage)
                    if raised is not None:
                        self.model.window.reserve_output_tokens(raised)
                        output_retried = True
                continuation.attempts += 1
                # Text only: do not leave an unexecuted native call in history,
                # and never redispatch tools merely to regenerate an answer.
                messages.append({"role": "assistant", "content": fragment})
                messages.append({"role": "user", "content": continuation.prompt()})
                continue

            if self.model.native:
                # The whole of the other protocol, in one branch and one
                # method. Everything it decides — an answer, a gate, a stop
                # — is decided by the same helpers the lines below use, so
                # there is one owner for what a dispatch emits and one for
                # what an answer is worth.
                done, repairs = await self._native_turn(
                    objective, index, reply, spent, step,
                    messages, transcript, repairs, capture)
                if done is not None:
                    return done
                continue

            messages.append({"role": "assistant", "content": reply})

            # The native calls are read under BOTH protocols. A server that
            # was handed `tools` answers in `tool_calls` whenever it likes,
            # whichever protocol the prompt asked for, and a decision that
            # arrived on the channel the loop was not watching used to be
            # thrown away as "not valid JSON" — see `_parse`.
            decision, problem = self._parse(
                reply, self._read_tool_calls(index, capture))
            if problem:
                # An empty reply, and nothing else reaches here now. Asked
                # again ONCE: a second empty reply is a model with nothing
                # to say, and going back around a third time spends an
                # analyst's tokens to be told so again.
                empty_replies += 1
                step.error = problem
                transcript.steps.append(step)
                self._reject(index, problem, **spent)
                if empty_replies > 1:
                    transcript.outcome = "incomplete"
                    return self._with_draft(transcript)
                messages.append({"role": "user", "content": problem})
                continue

            if "answer" in decision:
                done, repairs = await self._answered(
                    str(decision["answer"]), index, step, spent, messages,
                    transcript, repairs)
                if done is not None:
                    return done
                continue

            name = self._dispatch_name(str(decision.get("tool") or ""))
            arguments = decision.get("arguments") or {}
            if not isinstance(arguments, dict):
                problem = (
                    f'"arguments" must be a JSON object, got '
                    f"{type(arguments).__name__}. Retry with one JSON object."
                )
                step.tool, step.error = name, problem
                transcript.steps.append(step)
                self._reject(index, problem, tool=name, **spent)
                messages.append({"role": "user", "content": problem})
                continue

            step.tool, step.arguments = name, dict(arguments)

            # `_offers` and not `name in offered`: the bus is the authority
            # on what exists, and it is asked again before a refusal.
            if not self._offers(name):
                problem = self._no_such_tool(name, self.offered)
                step.error = problem
                transcript.steps.append(step)
                self._reject(index, problem, tool=name, **spent)
                messages.append({"role": "user", "content": problem})
                continue

            arguments = self._tool_arguments(name, arguments)
            step.arguments = dict(arguments)
            if name in self.plane.gated:
                # `None` back means the gate was ANSWERED on the control
                # channel while the run stood at it — the call was
                # dispatched, or it was refused and said so — and this turn
                # carries on with the step that already happened.
                stopped = await self._gate(
                    objective, index, name, arguments, step, transcript,
                    messages=messages, spent=spent)
                if stopped is not None:
                    return stopped
                transcript.steps.append(step)
                continue

            # The tool's own schema, on the way out. AFTER the gate, so a
            # gated call is still proposed exactly as written — what a
            # person approves has to be the bytes the model wrote, whatever
            # this would have said about them — and before the dispatch,
            # because the point is not to make the call.
            problem = self._schema_violation(name, arguments)
            if problem:
                step.error = problem
                transcript.steps.append(step)
                self._reject(index, problem, tool=name, **spent)
                messages.append({"role": "user", "content": problem})
                continue

            # Checked again here, after the model call this step spent: the
            # clock may have run out while the endpoint was answering, and
            # `tool_call` is emitted BEFORE the dispatch, so a watcher told
            # a call was about to happen must not then be told the mission
            # ended without it. The proposal is recorded as a step that did
            # not run, in the model's own words about what it wanted.
            stop = self.bounds.stop()
            if stop is not None:
                step.error = self._no_time_to_call(name, stop)
                transcript.steps.append(step)
                return self._stopped(transcript, stop)

            # The last boundary before the call is made, and the only place
            # `cancel_step` can act under this protocol: a turn is one
            # decision here, so "the rest of this step" is exactly this
            # dispatch. After it, the tool is the bus's and not this loop's.
            if self._cancel_step_asked():
                step.error = CANCEL_STEP_NOTE
                self._say(messages, CANCEL_STEP_NOTE)
                transcript.steps.append(step)
                continue

            await self._dispatch(step, index, spent, messages)
            transcript.steps.append(step)

        transcript.outcome = "budget_exhausted"
        # Which budget, with the numbers. `steps` and not `seconds`: the
        # `for` ran to its end, so the clock — if there was one — still had
        # room, and a consumer told "budget_exhausted" and nothing else
        # cannot tell a mission that needed more turns from one that needed
        # a faster endpoint.
        transcript.budget = BudgetExhausted(
            "steps", self.bounds.max_steps, len(transcript.steps))
        return self._with_draft(transcript)

    def _with_draft(self, transcript: MissionTranscript) -> MissionTranscript:
        """Hand over the abandoned draft, when the run ended without one.

        A wind-up turn, a step ceiling, or failed text continuation can leave
        a draft. A clock expiring during continuation also retains that text.
        A person's cancellation does NOT deliver it, and completed answers
        have their own path through grounding.

        **The outcome word is not touched.**  ``incomplete`` and
        ``budget_exhausted`` are the truth about the run, and a consumer
        that branches on them keeps branching on them.  What changes is
        that :attr:`~core.runtime.mission.MissionTranscript.answer` is no
        longer empty and ``delivered_draft`` says why — so a pane can show
        the model's words with a line about where they came from, instead
        of an outcome sentence over prose the reader has already watched
        arrive.

        The text is the model's, **unaltered**.  Nothing is appended to it:
        a run that abandoned a draft has no verdict to append, and a
        sentence written in here would be a caveat with no check behind it.
        Whatever the consumer wants to say about a delivered draft, it says
        beside the answer, from ``delivered_draft``.

        An empty draft returns the transcript exactly as it arrived, which
        is every run that never wrote an answer at all.
        """
        if transcript.answer or not self._draft:
            return transcript
        transcript.draft = self._draft
        transcript.answer = self._draft
        transcript.delivered_draft = True
        self.observer.emit(ANSWER, text=self._draft,
                           outcome=transcript.outcome, draft=True)
        return transcript

    # ── the pieces both protocols are made of ───────────────────────────

    def _say(self, messages: List[Dict[str, Any]], text: str,
             call_id: str = "") -> None:
        """Append what the loop is telling the model, in this protocol's shape.

        A ``user`` turn under the JSON protocol, which is what every one of
        these was until now and is byte for byte what it still is.  A
        ``tool`` message quoting the call it answers under the native one,
        because that is not a preference: an assistant turn that declared
        ``tool_calls`` and is followed by a ``user`` message is a **400**
        from an OpenAI-shaped server, and every declared call has to be
        answered — including the ones this loop refused, which is why the
        refusals go through here too rather than being written inline.
        """
        if self.model.native and call_id:
            messages.append({"role": "tool", "tool_call_id": call_id,
                             "content": text})
            return
        messages.append({"role": "user", "content": text})

    def _tool_arguments(self, name: str, arguments: Dict[str, Any]) -> Dict[str, Any]:
        """Repair an empty envelope before dispatch, never an approval proposal.

        The model recording/raw reply stays unchanged. The tool-call receipt
        records the actual arguments sent; no nonempty values are rewritten.
        """
        if name in self.plane.gated:
            return arguments
        try:
            info = self.plane.bus.describe_tool(name)
        except Exception:                       # pragma: no cover - defensive
            return arguments
        if not isinstance(info, dict) or "error" in info:
            return arguments
        return empty_envelope(info.get("input_schema"), arguments)

    def _dispatch_name(self, name: str, offered: Optional[Sequence[str]] = None) -> str:
        """Resolve one unambiguous spelling in the active plane, never a gate.

        Skill prose uses run_code; a bridge may register mcp.run_code. Repeated
        spelling refusals taught the model that the advertised tool was absent.
        Use the same whole-tool comparison as skill resolution, not suffix or
        fuzzy matching. Raw model replies stay recorded; dispatch receipts name
        the actual tool. Approval proposals retain their original spelling.
        """
        choices = self.offered if offered is None else offered
        if name in choices:
            return name
        canonical = self._near_miss(name, choices)
        if canonical and canonical not in self.plane.gated:
            return canonical
        return name

    def _schema_violation(self, name: str, arguments: Dict[str, Any]) -> str:
        """What is wrong with *arguments* against the tool's own schema, or ``""``.

        The schema comes off :meth:`~core.tools.bus.ToolBus.describe_tool`
        — the same place the catalogue's argument summary comes from and
        the same place a native request's ``parameters`` come from — so the
        prompt, the wire and this check cannot describe one tool three
        ways.  A bus that cannot describe the tool checks nothing: the
        dispatch below is about to fail on its own, and inventing a refusal
        here would hide why.

        Read :mod:`core.runtime.schema_check` for what this does and does
        not catch.  It is worth stating in one line at the call site: it
        catches a *shape* the tool declared, and it does not catch a
        well-typed argument meant for a different tool.
        """
        try:
            info = self.plane.bus.describe_tool(name)
        except Exception:                       # pragma: no cover - defensive
            return ""
        if not isinstance(info, dict) or "error" in info:
            return ""
        return check_arguments(name, info.get("input_schema"), arguments)

    async def _dispatch(self, slot: Any, index: int, spent: Dict[str, Any],
                        messages: List[Dict[str, Any]]) -> None:
        """Call one tool and tell everyone what happened.

        *slot* is whatever carries this call: the :class:`MissionStep`
        itself under the JSON protocol, where a turn is a call, and a
        :class:`MissionCall` under the native one, where it is one of
        several.  The two share their field names precisely so this method
        can be the single owner of "what a dispatch does" — the alternative
        is a second copy of ten lines that emit records, and the swarm's
        six-of-ten grounding fields are what a second copy looks like a
        month later.
        """
        name = str(slot.tool or "")
        arguments = dict(slot.arguments)
        # The ordinal is ABSENT on the first call of a turn and on every
        # call of a JSON-protocol run, so a consumer that has never heard
        # of it reads exactly the stream it read before.
        ordinal = {"call": slot.ordinal} if getattr(slot, "ordinal", 0) else {}
        self.observer.emit(TOOL_CALL, index=index, tool=name,
                   arguments=dict(arguments), **ordinal, **spent)
        if self.store.ticket is not None and name == self.store.ticket.tool:
            # HERE and not at the door: a resumed run that answers
            # without calling anything, or runs out of steps, has not
            # used anybody's yes, and burning one on a run where nothing
            # happened teaches an operator to approve the same act twice.
            # Before the dispatch, so a store that refuses to spend —
            # somebody else already did, the record moved underneath us —
            # stops the call rather than following it. That refusal is
            # allowed to end the mission: failing closed is the only
            # direction this may fail in.
            self.store.ticket.spend()
        # The remaining wall clock rides down as a ceiling on the call,
        # where the bus takes one, so a tool cannot run past the
        # deadline by more than its own bounded slack.
        call = dict(arguments)
        call.update(self._deadline_ceiling())
        # And the step this call belongs to, for the audit's own column.
        # It USED to be left in `bus.audit_context` — a mutable dict on a
        # bus that serves chat turns and kernel roles too — immediately
        # before the awaited dispatch below. One run at a time that was
        # merely indirect; two children of one turn dispatching at once
        # made it wrong, because the second child's write landed before
        # the first child's entry was built and both were stamped with
        # the second's index. A column that is wrong is worse than one
        # that is absent. It rides the call now, exactly as `deadline_s`
        # does and for the same reason: the keyword is the BUS's own and
        # is consumed there, so it is not an argument invented for
        # somebody else's schema. A bus that does not name it gets none.
        if self._bus_takes_step:
            # The number the WIRE carries, not this loop's own counter.
            # A stage counts its steps from zero and the turn's sequence is
            # the observer's, so an audit filled in from `index` would say
            # "step 0" of the first step of every child. One owner of
            # "which step is this" — see `Observer.numbered`.
            call["step"] = self.observer.numbered(index)
        # Which child is asking, for the mission's OWN store tool and for
        # nothing else. One `mission_result` is registered for the whole
        # turn — the model is told one name whatever branch it is on —
        # and the descriptor behind it routes on this word to the store
        # of the child that called. `{}` on every other tool and on every
        # run without children, so nothing else ever sees it. See
        # `ToolPlane.store_routing`.
        call.update(self.plane.store_routing(name))
        # On a worker thread, for the reason the model call is: a dispatch
        # is a subprocess or a server, it is the other place a mission
        # spends real time, and a loop blocked inside it is a loop that
        # cannot run a sibling child or drain a control channel. The bus
        # is unchanged and is still called exactly once with exactly these
        # arguments — `deadline_s` included, which is the only ceiling a
        # tool has ever been given and is not a timeout on this await.
        #
        # The MCP bus reaches its server through a second hop: a client
        # with its own loop on its own thread, entered by
        # `run_coroutine_threadsafe`. Awaiting that session directly from
        # here would delete the hop, and it is NOT done in this lane —
        # `ToolBus.dispatch` is where capability gating, the audit entry
        # and the sandbox live, and an async path to the session that
        # skipped them would be a second dispatcher with a different
        # governance story. See ROADMAP.md §2.6.3.
        if self.store.task is None:
            result = await asyncio.to_thread(self.plane.bus.dispatch, name, **call)
        else:
            with self.store.task.using(self.results):
                result = await asyncio.to_thread(self.plane.bus.dispatch, name, **call)
        if self.bounds.supervisor is not None:
            # The WHOLE result and the exit code with it, not the bounded
            # rendering the model is shown: what makes a repetition a
            # repetition is whether the bytes are the same, two different
            # 40 KB listings cut to the same first 4 KB are not the same
            # result, and a tool that starts succeeding is progress even
            # when its output has not changed.
            self.bounds.supervisor.saw_call(
                name, arguments,
                f"{result.exit_code}\x00{result.stdout}\x00{result.stderr}")
        slot.exit_code = result.exit_code
        slot.output = result.stdout
        slot.error = result.stderr
        source = (self.results.get(str(arguments.get("handle") or "").strip())
                  if name == self.plane.store_tool else None)
        stored = self.results.record(
            name, arguments,
            text=result.stdout,
            evidence=getattr(result, "evidence", "") or "",
            exit_code=result.exit_code,
            quoted_history=((self.store.task is not None and name == TASK_TOOL)
                            or (name == self.plane.store_tool
                                and self.results.is_history_read(arguments))),
            redacted=source.redacted if source is not None else False,
        )
        receipt: Mapping[str, object] = {}
        if self.store.runs is not None and self.store.run_id:
            from core.runtime.receipt_checkpoint import ReceiptCheckpoint
            receipt = ReceiptCheckpoint(self.store.runs, self.store.run_id).save(
                stored, index=self.observer.numbered(index),
                call=getattr(slot, "ordinal", 0), branch=self.observer.name,
                error=result.stderr or "")
        slot.handle = stored.handle
        # THE ONE PLACE a receipt is durably known — the bus has answered,
        # the whole result is in the store under the handle the model can
        # quote, and every protocol, every child of a staged turn and every
        # replayed dispatch passes through this line. A shadow attached to
        # `tool_result` would be attached to the stream rather than to the
        # run; one on `RecordingBus` would miss every run nobody recorded.
        # See `core.runtime.cognition`, which owns what a receipt is worth.
        # The call cannot fail: every method on that object is total, and a
        # mission is never told that cognition had a bad day.
        if self.store.cognition is not None and not stored.quoted_history:
            self.store.cognition.receipt(name, self._receipt_seq(stored.handle),
                                         stored.text, stored.evidence)
        rendered, slot.truncated = self._render_result(
            name, result, stored.handle,
            already=self.results.first_identical(stored),
        )
        # The WHOLE result, not the bounded rendering. The bound exists
        # because a model's context is finite; a watcher's is not, and a
        # pane showing an analyst 60% of a governed listing because the
        # model could only be shown that much would be inventing a limit
        # nobody imposed.
        self.observer.emit(TOOL_RESULT, index=index, tool=name,
                   arguments=dict(arguments),
                   ok=result.exit_code == 0, exit_code=result.exit_code,
                   output=result.stdout or "", error=result.stderr or "",
                   handle=stored.handle, truncated=slot.truncated,
                   **({"quoted_history": True} if stored.quoted_history else {}),
                   **({"redacted_receipt": True} if stored.redacted else {}),
                   **({"receipt": receipt} if receipt else {}),
                   **ordinal)
        if self.store.task is not None:
            self.store.task.observe(stored, receipt, branch=self.observer.name)
            self.store.task.checkpoint()
        self._say(messages, rendered, getattr(slot, "call_id", ""))
        # The moment a plane can have changed: a dispatch is the only thing
        # this loop does that a server can watch, and `add_a_tool`-shaped
        # tools exist. Noticed here, announced at the next step boundary —
        # see `_relearn_the_plane` and the `_plane_news` block in `_loop`.
        self._relearn_the_plane()

    async def _answered(self, answer: str, index: int, step: MissionStep,
                        spent: Dict[str, Any],
                        messages: List[Dict[str, Any]],
                        transcript: MissionTranscript, repairs: int,
                        call_id: str = "",
                        ) -> Tuple[Optional[MissionTranscript], int]:
        """The answer path, for whichever protocol produced the text.

        ``(transcript to return, repairs)`` — the first is ``None`` when
        the loop should carry on, which is the grounding repair turn and
        nothing else.

        One method rather than one per protocol.  What an answer is worth
        — whether it is grounded, whether a repair turn is spent, what
        ``grounding`` and ``answer`` carry and in which order — is a
        property of the mission and not of how the text arrived, and a
        native run whose caveat path drifted from the JSON one would be
        two agents wearing one name.

        :meth:`_verdict` is awaited **through
        :func:`asyncio.to_thread`** and is still an ordinary method,
        which is deliberate on both counts: it may ask a critic, which is
        a second endpoint and therefore a second thing not to block the
        loop on; and the staged path calls the same method from
        synchronous code, so it stays callable there.  One
        implementation, two callers, and the awaited one does not hold
        the loop while a critic thinks.
        """
        answer = self.compose_task_answer(answer)
        report = self._ground(answer, repairs)
        transcript.grounding = report

        if report is not None and report.ran and not report.grounded:
            if repairs < self.personality.grounding.max_repairs:
                repairs += 1
                # KEPT BEFORE IT IS SENT BACK. This is the one place a
                # complete answer is written and not returned, so it is the
                # one place the draft can be taken. If the model never
                # writes another — a wind-up that does not answer, a step
                # ceiling, a run that spends the rest of itself on refused
                # calls — this is what the run has to show for itself, and
                # the alternative is an outcome word over prose the
                # consumer was already streamed.
                self._draft = answer
                problem = self._repairing_turn(report, repairs)
                step.error = problem
                transcript.steps.append(step)
                self._say(messages, problem, call_id)
                # The one continuation that is not another attempt at the
                # mission: the model answered and is being asked to say the
                # same thing with its citations in it. A wind-up turn that
                # produced an unsupported answer gets its repair turn for
                # exactly this reason — see the top of `_loop`.
                self._repairing = True
                return None, repairs
            # One repair turn was spent and the claim is still
            # unsupported. The answer is kept — deleting it would
            # hide a finding — and says so about itself.
            marked = self._caveated(report, repairs)
            transcript.grounding = marked
            transcript.answer = answer + marked.caveat
            transcript.outcome = "answered_with_caveat"
            transcript.steps.append(step)
            await asyncio.to_thread(
                self._verdict, transcript.objective, answer, marked,
                repairs=repairs, caveat=marked.caveat)
            self.observer.emit(ANSWER, text=transcript.answer,
                       outcome=transcript.outcome, **spent)
            return transcript, repairs

        if report is not None:
            # `report` and not a copy of it: `_ground` already put this
            # run's repair count on what it returned, which is the one
            # place that arithmetic happens.
            await asyncio.to_thread(
                self._verdict, transcript.objective, answer, report,
                repairs=repairs)
        transcript.answer = answer
        transcript.outcome = "answered"
        transcript.steps.append(step)
        self.observer.emit(ANSWER, text=answer,
                           outcome=transcript.outcome, **spent)
        return transcript, repairs

    # ── what an answer is worth: four owners, and TWO callers ───────────
    #
    # The staged path's synthesizer writes an answer too, over the whole
    # turn's evidence, and it used to check that answer with a loop of its
    # own — a second reading of "a report that could not run", a second
    # caveat, a second `grounding` record built by hand.  It calls these
    # four now.  What it cannot share is the *asking*: this loop's repair
    # is another turn of the loop and the synthesizer's is one more call
    # to a model with no tools, which are genuinely two things and not one
    # thing written twice.  Everything either of them decides ABOUT an
    # answer is here.

    def _repairing_turn(self, report: GroundingReport, repairs: int) -> str:
        """Announce a repair turn; return what to ask the model for.

        A repair turn is a whole extra round-trip to the model and, from
        outside, looks exactly like a stall.  Said out loud so a watcher
        can show WHY the answer is taking longer — the check caught
        something — and the record that follows it is the verdict.

        The prompt comes back rather than being written twice: the
        announcement and the question are one act, and the staged path
        spent its repair turns silently for as long as they were two.
        """
        self.observer.emit(GROUNDING, **_grounding_record(
            report, repairs=repairs, repairing=True))
        return self.personality.grounding.repair_prompt(report)

    def _caveated(self, report: GroundingReport,
                  repairs: int) -> GroundingReport:
        """The report an answer that stayed unsupported wears.

        The answer is kept — deleting it would hide a finding — and says
        so about itself, in the validator's own sentence.  The report is
        rebuilt rather than edited because what is carried forward is
        exactly ``results``: a caveat is a fact about the run and not a
        check that ran.
        """
        return GroundingReport(
            results=report.results, repairs=repairs,
            caveat=self.personality.grounding.caveat(report))

    def _verdict(self, objective: str, draft: str, report: GroundingReport,
                 *, repairs: int, caveat: str = "",
                 evidence: Optional[Sequence[str]] = None) -> None:
        """The ``grounding`` record, critic row included — the ONE emitter.

        Emitted BEFORE the ``answer`` it is about, always, so a consumer
        building a frame around the prose already knows what to mark it
        with.  A caveat that arrives after the text it qualifies is a
        caveat that can be rendered separately from it.

        *draft* is what the model wrote and not what the run will return:
        the critic is asked about the model's words, and the caveat is
        this harness's own sentence about them — a critic shown its own
        harness's caveat is being asked to review the grader.

        The second opinion is asked on the clean path too, where it
        declines: no rule in :mod:`core.critic.triggers` fires on a
        grounded answer, and the call is made anyway so that the decision
        has ONE owner.  A branch that skipped asking would be a second
        copy of the trigger policy, written in ``if``s.

        Synchronous, with two callers that reach it differently: the loop
        awaits it on a worker thread (see :meth:`_answered`) because the
        critic is an endpoint, and the staged path's synthesizer calls it
        straight, from code that is not in an event loop.  The record it
        writes is the same record either way — the emitting is
        :class:`Observer`'s, which is one choke point whichever thread
        reaches it, and the two callers are serialised by the ``await``.
        """
        self.observer.emit(GROUNDING, **_grounding_record(
            report, repairs=repairs, caveat=caveat,
            opinions=self._second_opinion(
                objective, draft, report,
                answered_with_caveat=bool(caveat), evidence=evidence)))

    def _second_opinion(self, objective: str, answer: str,
                        report: GroundingReport, *,
                        answered_with_caveat: bool,
                        evidence: Optional[Sequence[str]] = None,
                        ) -> List[Dict[str, Any]]:
        """This run's evidence, put to :func:`second_opinion`.

        A thin call and deliberately thin: what a critic row looks like is
        the module function's, and what THIS object contributes is the
        evidence its own result store holds — unless a caller names other
        evidence, which the staged path does because a turn's evidence is
        the union of five sub-missions' stores and no one of them.

        It runs **before** the ``answer`` record, like the grounding verdict
        it sits beside, so a consumer framing the prose has the whole
        verdict before the prose arrives.  Under streaming the text has
        already gone out as ``answer_delta`` fragments, so what this delays
        is the authoritative record and not the reader's first sight of the
        answer.
        """
        return second_opinion(
            self.personality.critic, objective, answer,
            self.results.evidence_texts() if evidence is None else evidence,
            unsupported=report.unsupported,
            answered_with_caveat=answered_with_caveat)

    async def _gate(self, objective: str, index: int, name: str,
                    arguments: Dict[str, Any], step: MissionStep,
                    transcript: MissionTranscript, *, skipped: int = 0,
                    call: Optional[MissionCall] = None,
                    messages: Optional[List[Dict[str, Any]]] = None,
                    spent: Optional[Dict[str, Any]] = None,
                    ) -> Optional[MissionTranscript]:
        """STOP, write the proposal down — and, if anybody is listening, wait.

        ``None`` back means the gate was **answered in this turn** and the
        loop should carry on: a yes was recorded and the one call it
        authorised has been dispatched, or a no was recorded and the model
        has been told.  A transcript back is the behaviour this method has
        always had — the mission ends here holding the exact call it
        proposed, and somebody who is not this process decides later.

        **Waiting is what a control channel buys**, and it buys nothing
        else here.  Without one — the default, and every run before this
        parameter existed — the call is not dispatched, not retried and not
        handed back to the model to work around.  With one, the ask is
        still written down first, the ``gate_requested`` record still goes
        out first, and only then does the runner wait: what arrives is a
        decision somebody *sent*, recorded through the same
        :class:`ApprovalStore` the ``--approval`` path reads and signed
        with the name that platform put on it.  Nothing here reads a state
        and concludes a yes; nothing here times out into one either — the
        wait running out is exactly the :data:`AWAITING_APPROVAL` a run
        without a channel would have reached, with the record left
        ``pending`` for ``--approval`` on a later turn.

        *skipped* is how many further calls the same reply asked for and
        did **not** get: only the native protocol can produce more than
        one, and a person reading "the mission stopped here" is entitled
        to know that two other calls the model wanted were dropped with
        it rather than run behind the gate's back.  Zero adds no words, so
        a JSON-protocol gate says exactly what it always said — and where
        a decision may arrive in-turn the sentence says *held* rather than
        *not dispatched*, because on a yes those later calls do run.
        """
        waiting = self._can_wait_for_a_decision()
        reason = (
            f"{name} needs a person's approval on this deployment. It "
            f"has been proposed exactly as written and NOT called. "
            f"Nothing further happens on this mission until somebody "
            f"decides.")
        if skipped:
            plural = "" if skipped == 1 else "s"
            reason = (
                f"{reason} The {skipped} later call{plural} in the same "
                f"reply {'is' if skipped == 1 else 'are'} HELD: "
                f"{'it runs' if skipped == 1 else 'they run'} only if this "
                f"is approved and the mission carries on."
                if waiting else
                f"{reason} The {skipped} later call{plural} in the same "
                f"reply {'was' if skipped == 1 else 'were'} NOT dispatched "
                f"either.")
        if waiting:
            reason = (
                f"{reason} A decision sent on this run's control channel is "
                f"honoured while the run stands here.")
        # Written down BEFORE the record goes out, so the id a
        # watcher is handed is an id something can already be
        # decided against. This process is about to exit; a request
        # that lived only in the consumer's memory is the defect the
        # store exists to fix.
        approval_id, trouble = self._request_approval(
            objective, name, arguments, reason)
        if trouble:
            reason = f"{reason} {trouble}"
        carried = {"approval_id": approval_id} if approval_id else {}
        # BEFORE the wait, and that is the whole ordering: the platform
        # cannot answer a request it has not been shown, and this record is
        # what shows it — carrying the `approval_id` the decision has to
        # quote back.
        self.observer.emit(GATE_REQUESTED, index=index, tool=name,
                   arguments=dict(arguments), reason=reason, **carried)

        if waiting and approval_id:
            # Awaited, not slept on: the window is five minutes by default
            # because the thing on the other end is a person being paged,
            # and five minutes of `time.sleep` on the loop's own thread
            # would be five minutes in which this run's siblings could not
            # take a step. The wait itself is unchanged — same predicate,
            # same window, same three ways to come back with nothing — see
            # `ControlChannel.await_for`, which shares every decision it
            # makes with the synchronous `wait_for` beside it.
            decision = await self.bounds.control.await_for(
                lambda command: (
                    command.get("control") == GATE_DECISION
                    and command.get("approval_id") == approval_id),
                self._gate_window())
            if decision is not None:
                approved, trouble = _record_decision(
                    self.store.approvals, approval_id, decision)
                if not trouble:
                    return await self._answered_gate(
                        approved, decision, index, name, step, call,
                        messages if messages is not None else [],
                        dict(spent or {}))
                # Fail closed and say so. A decision that could not be
                # recorded is not a decision: the call is not made, and the
                # mission stops where it would have stopped anyway.
                reason = f"{reason} {trouble}"

        # On the CALL when there is one, and on the step otherwise. A
        # native turn's problems belong to the call that had them — the
        # step is the turn, and a turn with three calls has no single
        # error — while a JSON turn is its call and keeps the field a
        # transcript reader has always read.
        if call is not None:
            call.error = reason
        else:
            step.error = reason
        transcript.steps.append(step)
        transcript.outcome = AWAITING_APPROVAL
        transcript.awaiting = {"tool": name,
                               "arguments": dict(arguments),
                               **carried}
        return transcript

    # ── a gate somebody answers while the run is still standing at it ───

    def _can_wait_for_a_decision(self) -> bool:
        """Whether this gate has anybody to wait for.

        All three have to be true.  A channel, or there is nowhere for a
        decision to arrive from; a **store**, or there is nothing to record
        it in and no id to address it to — and an unrecorded yes is the
        standing permission :mod:`core.runtime.approvals` exists not to
        have; and a window greater than zero, which is how a caller turns
        the whole behaviour off without taking the channel away.
        """
        return (self.bounds.control is not None
                and self.store.approvals is not None
                and self.bounds.gate_wait_s > 0)

    def _gate_window(self) -> float:
        """``min(what the caller allows, what is left of the clock)``.

        The deadline wins where it is shorter, because a run that waited
        five minutes for a person and then reported that it had run out of
        seconds would have spent the operator's whole budget standing
        still.  Negative remaining floors at zero — :meth:`wait_for
        <core.runtime.control.ControlChannel.wait_for>` returns at once,
        which is the honest reading of a clock that is already past.
        """
        window = self.bounds.gate_wait_s
        remaining = (self.bounds.deadline.remaining()
                     if self.bounds.deadline is not None else None)
        if remaining is not None:
            window = min(window, max(0.0, remaining))
        return window

    async def _answered_gate(self, approved: bool, decision: Dict[str, Any],
                             index: int, name: str, step: MissionStep,
                             call: Optional[MissionCall],
                             messages: List[Dict[str, Any]],
                             spent: Dict[str, Any]) -> None:
        """Carry out a decision that arrived in time.  Always ``None``.

        ``None`` is the caller's signal to carry on, and both outcomes are
        that: an approved call is dispatched **now**, in this step, under
        this ``index``, so a consumer sees the ``tool_call`` it asked about
        following the ``gate_requested`` that asked; a refused one tells the
        model, in the shape its protocol requires, and the loop asks again.

        The approved call is dispatched **exactly as proposed** and is not
        put through :meth:`_schema_violation` on the way.  What a person
        approves has to be the bytes that run — a harness that refused a
        call somebody had just said yes to would be answering a gate it did
        not open, and the tool's own refusal is the honest place for a
        malformed argument to land.
        """
        who = str(decision.get("decided_by") or "")
        slot = call if call is not None else step
        if approved:
            await self._dispatch(slot, index, spent, messages)
            return None
        note = str(decision.get("note") or "").strip()
        refusal = (
            f"{name} was REFUSED by {who}"
            + (f": {note}" if note else ".")
            + f" The call was not made and will not be. Do not propose it "
              f"again; answer with what you have, or find another way.")
        slot.error = refusal
        self._say(messages, refusal, getattr(slot, "call_id", ""))
        return None

    # ── the native protocol ─────────────────────────────────────────────

    def _read_tool_calls(self, index: int,
                         capture: Optional[SideChannels] = None,
                         ) -> List[Dict[str, Any]]:
        """This turn's calls off the side channel, normalized.

        Never raises, for the reason :meth:`Model.spend` does not: a side
        channel that throws must not be able to end a mission, and a turn
        with no readable calls is handled below as a turn with no calls —
        which is a case the protocol has to have anyway, because a server
        may answer in ``content`` despite ``tool_choice="required"``.

        Every id is filled in here, once, so that the assistant turn and
        the result messages that quote it cannot disagree: a provider that
        gave no id gets one made of the step and the position, which is
        unique inside a conversation and stable across a re-render.

        *capture* is **whose** calls these are, and it matters more here
        than it does for the cost: a misread invoice is wrong, a misread
        decision is another child's tool call dispatched under this
        turn's name and quoted back to the model as its own.  ``None``,
        or a slot nothing filled, falls back to :attr:`Model.tool_calls_fn`
        exactly as before.
        """
        if capture is not None and capture.filled:
            raw = capture.tool_calls
        else:
            try:
                raw = (self.model.tool_calls_fn()
                       if self.model.tool_calls_fn is not None else None)
            except Exception:                   # pragma: no cover - defensive
                raw = None
        calls: List[Dict[str, Any]] = []
        for position, entry in enumerate(list(raw or ())):
            if not isinstance(entry, dict):
                continue
            name = str(entry.get("name") or "").strip()
            if not name:
                continue
            arguments = entry.get("arguments")
            calls.append({
                "id": str(entry.get("id") or "") or f"call_{index}_{position}",
                "name": name,
                "arguments": dict(arguments) if isinstance(arguments, dict)
                else {},
                # Kept verbatim when the backend has it: what goes back to
                # the model as its own turn should be what the model
                # emitted, down to the key order, and a re-serialization is
                # a paraphrase of the model to itself.
                "raw": entry.get("arguments_raw"),
                "shaped": isinstance(arguments, dict) or arguments is None,
                # And whatever the provider put on the call that this repo
                # cannot name — a signature over the reasoning behind it, a
                # vendor's own block. Carried opaquely and handed back by
                # `_assistant_turn` in the position it arrived in, because
                # some providers refuse the next request without it. See
                # `core.runtime.messages`.
                "extra": entry.get("extra") or {},
            })
        return calls

    @staticmethod
    def _assistant_turn(reply: str,
                        calls: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
        """The model's own turn, in the shape a server will take back.

        Through :func:`core.runtime.messages.assistant_turn`, which owns
        that shape — the same function a resume rebuilds its turns with, so
        a conversation this loop assembled and one it read back off a log
        cannot be two dialects.  Kept as a method because the loop calls it
        as one and the name is the one the protocol docstring points at.
        """
        return assistant_turn(reply, calls)

    async def _native_turn(
        self, objective: str, index: int, reply: str,
        spent: Dict[str, Any], step: MissionStep,
        messages: List[Dict[str, Any]], transcript: MissionTranscript,
        repairs: int, capture: Optional[SideChannels] = None,
    ) -> Tuple[Optional[MissionTranscript], int]:
        """One native turn: read the calls, run them, or answer.

        ``(transcript to return, repairs)``, with ``None`` meaning carry
        on — the same shape :meth:`_answered` returns and for the same
        reason.

        The rules are the class docstring's ``protocol`` paragraph, and
        this is the only place they are implemented.

        *capture* travels beside *spent* and for the same reason: both are
        facts about the one call this turn is reading, taken where it
        produced them rather than off a slot its siblings share.
        """
        calls = self._read_tool_calls(index, capture)
        messages.append(self._assistant_turn(reply, calls))
        answers = [call for call in calls if call["name"] == ANSWER_TOOL]
        wanted = [call for call in calls if call["name"] != ANSWER_TOOL]

        # `usage` rides the FIRST record this turn emits and no other.
        # It is the cost of one model call, and a turn that made three
        # dispatches did not pay for the call three times — a consumer
        # summing the per-record field would report a run at triple what
        # it cost.
        pending = dict(spent)

        def cost() -> Dict[str, Any]:
            taken = dict(pending)
            pending.clear()
            return taken

        def reject(problem: str, call_id: str = "", tool: str = "") -> None:
            self._reject(index, problem,
                         **({"tool": tool} if tool else {}), **cost())
            self._say(messages, problem, call_id)

        if not calls:
            # Some servers answer in prose despite `tool_choice="required"`,
            # and prose that says something is an answer: refusing it would
            # spend a turn asking again for text already written. Prose that
            # says nothing is the one case with nothing to salvage.
            text = reply.strip()
            if text:
                return await self._answered(
                    text, index, step, cost(), messages, transcript,
                    repairs)
            problem = (
                f"That reply carried no function call and no text. Every "
                f"reply must call one of the declared functions; call "
                f"{ANSWER_TOOL}(text=\"…\") when you are ready to finish.")
            step.error = problem
            transcript.steps.append(step)
            reject(problem)
            return None, repairs

        if answers and not wanted:
            if len(answers) > 1:
                problem = (
                    f"You called {ANSWER_TOOL} {len(answers)} times in one "
                    f"reply. An answer is one thing: call it once, alone, "
                    f"with the whole of what you want to say.")
                step.error = problem
                transcript.steps.append(step)
                for call in answers:
                    reject(problem, call["id"], ANSWER_TOOL)
                return None, repairs
            call = answers[0]
            problem = (
                "" if call["shaped"] else
                f"{ANSWER_TOOL} was called with arguments that are not a "
                f"JSON object.")
            problem = problem or check_arguments(
                ANSWER_TOOL, ANSWER_FUNCTION["function"]["parameters"],
                call["arguments"])
            if problem:
                step.error = problem
                transcript.steps.append(step)
                reject(problem, call["id"], ANSWER_TOOL)
                return None, repairs
            return await self._answered(
                str(call["arguments"]["text"]), index, step, cost(), messages,
                transcript, repairs, call_id=call["id"])

        # Set the moment the operator asks, and never cleared inside this
        # turn: "cancel the rest of this step" means the rest of it, not
        # the next call only. It dies with the turn, because the next step
        # is a decision the model has not made yet.
        cancel_step = False
        declared_at_start = (set(self.offered)
                             if self.personality.deferred_skills is not None else None)

        for ordinal, entry in enumerate(wanted):
            name = self._dispatch_name(
                entry["name"], sorted(declared_at_start) if declared_at_start is not None else None)
            arguments = entry["arguments"]
            # The call boundary this protocol has and the JSON one does
            # not: a turn may carry several calls, and the operator gets to
            # stop the ones that have not gone out. Asked before anything
            # else about this call, so a `cancel_step` sent while the
            # previous call was in flight catches this one.
            if cancel_step or self._cancel_step_asked():
                cancel_step = True
                step.calls.append(MissionCall(
                    tool=name, arguments=dict(arguments),
                    call_id=entry["id"], ordinal=ordinal,
                    error=CANCEL_STEP_NOTE))
                # Every declared call has to be answered or the next
                # request is a 400 — including the ones nobody ran.
                self._say(messages, CANCEL_STEP_NOTE, entry["id"])
                continue
            if not entry["shaped"]:
                problem = (
                    f"{name} was called with arguments that are not a JSON "
                    f"object. Call it again with an object of the arguments "
                    f"it declares.")
                step.calls.append(MissionCall(
                    tool=name, arguments=dict(arguments),
                    call_id=entry["id"], ordinal=ordinal, error=problem))
                reject(problem, entry["id"], name)
                continue
            if ((declared_at_start is not None and name not in declared_at_start)
                    or not self._offers(name)):
                # Unreachable through a decoder constrained to the declared
                # namespace, which is the point of the protocol — and kept
                # anyway, because the constraint is the SERVER's promise and
                # a mission must not crash on a server that broke it. It is
                # also where a plane that grew a moment ago is picked up:
                # `_offers` asks the bus before it refuses, so a tool the
                # bridge registered while the model was writing is dispatched
                # rather than denied.
                problem = self._no_such_tool(name, self.offered)
                step.calls.append(MissionCall(
                    tool=name, arguments=dict(arguments),
                    call_id=entry["id"], ordinal=ordinal, error=problem))
                reject(problem, entry["id"], name)
                continue
            arguments = self._tool_arguments(name, arguments)
            call = MissionCall(tool=name, arguments=dict(arguments),
                               call_id=entry["id"], ordinal=ordinal)
            step.calls.append(call)
            if name in self.plane.gated:
                # The turn ends HERE, on this call — unless somebody
                # answers the gate on the control channel while it stands,
                # in which case `_gate` dispatches (or refuses) this one
                # call and hands back `None`, and the calls after it run in
                # their turn. The ones before it have already run and are
                # on the record; the ones after it are not dispatched if
                # the mission stops, and the reason says how many.
                stopped = await self._gate(
                    objective, index, name, arguments, step, transcript,
                    skipped=len(wanted) - ordinal - 1, call=call,
                    messages=messages, spent=cost())
                if stopped is not None:
                    return stopped, repairs
                continue
            problem = self._schema_violation(name, arguments)
            if problem:
                call.error = problem
                reject(problem, entry["id"], name)
                continue
            stop = self.bounds.stop()
            if stop is not None:
                call.error = self._no_time_to_call(name, stop)
                transcript.steps.append(step)
                return self._stopped(transcript, stop), repairs
            await self._dispatch(call, index, cost(), messages)

        # Last, so the model reads its results before it reads the note,
        # and only ever as a note: the tools ran, so the reply was not
        # wasted, and the answer it wrote before seeing them is exactly the
        # answer that should not stand.
        for entry in answers:
            self._say(messages,
                      f"{ANSWER_TOOL} was IGNORED: you called it alongside "
                      f"tool calls, so the tools ran and the answer did not. "
                      f"Answer when you have the results — call "
                      f"{ANSWER_TOOL} alone.",
                      entry["id"])
        transcript.steps.append(step)
        return None, repairs

    def _request_approval(
        self, objective: str, tool: str, arguments: Dict[str, Any],
        reason: str,
    ) -> Tuple[str, str]:
        """``(approval_id, trouble)`` — the durable record for one gate.

        ``("", "")`` when no store was injected: the loop as it ran before
        approvals were durable, which is what a test and a library caller
        holding their own gate machinery still want.

        A store that cannot write is **said out loud** rather than swallowed.
        The gate has already done its job — nothing is dispatched either way
        — but a request with no record is a request nobody can ever answer,
        and an operator who is never told that is waiting on a decision that
        cannot be made.  Same lesson as the audit log's failed write: a bare
        ``pass`` around a record that did not get written is how a run comes
        to look complete and be unaccountable.

        It writes and returns; there is nothing here that reads a state, and
        nothing here that could produce an approved one.
        """
        if self.store.approvals is None:
            return "", ""
        try:
            return self.store.approvals.request(
                tool=tool, arguments=dict(arguments), objective=objective,
                run_id=self.store.run_id, reason=reason), ""
        except OSError as exc:
            return "", (
                f"NO DURABLE RECORD of this request could be written "
                f"({exc}), so there is nothing for anybody to decide "
                f"against — the call is still not made, and asking again "
                f"will not help until the approvals directory is writable.")

    # ── being steered from outside ──────────────────────────────────────

    def _steer(self, messages: List[Dict[str, Any]]) -> List[str]:
        """Take the step boundary's commands off the channel.  Returns the
        injected texts, in the order they were sent.

        The **only** place an ``inject`` is applied, and the reason is the
        one thing that makes injection safe: here, the model has just
        finished a turn and has not begun the next one, so an operator's
        instruction is a message in a conversation rather than an edit to a
        decision already taken.  A channel read after the reply and before
        the dispatch would put "look at the second corpus" between the
        model choosing the first and the tool fetching it.

        The texts come back rather than being emitted from inside, because
        they ride ``step_started`` — one record, one emitter, and a field
        added by a second one is how six of ten grounding fields came to be
        hand-listed.

        A ``cancel_step`` that arrives here missed its step: the call it
        meant to stop has already been dispatched, so there is nothing to
        skip and the ask becomes a sentence for the model (see
        :data:`CANCEL_STEP_LATE`).  Anything else waiting — a decision for
        a gate that closed while it was in flight — is dropped with one
        line on stderr, because a decision nobody can apply must not look
        like one that was applied.
        """
        if self.bounds.control is None:
            return []
        injected: List[str] = []
        # Arrival order, not kind order: two injections and a late
        # cancel_step reach the model in the order the operator sent them,
        # which is the only order they mean anything in.
        for command in self.bounds.control.poll():
            word = command.get("control")
            if word == INJECT:
                text = str(command.get("text") or "")
                # A plain user turn in BOTH protocols. A native turn's
                # `tool` messages answer calls; this answers nothing — it
                # is somebody talking, and `user` is the role for that.
                messages.append({"role": "user", "content": text})
                injected.append(text)
                if self.store.task is not None:
                    self.store.task.revise_objective(text)
            elif word == CANCEL_STEP:
                messages.append({"role": "user",
                                 "content": CANCEL_STEP_LATE})
            else:
                self.bounds.control.warn(
                    f"control: dropped a {word} for "
                    f"{command.get('approval_id', '?')} — this run is not "
                    f"waiting on it any more")
        return injected

    def _cancel_step_asked(self) -> bool:
        """Whether the operator has asked to drop the rest of this step.

        Takes **only** ``cancel_step`` off the channel and leaves everything
        else where it was: an injection swallowed at a call boundary would
        be an instruction the model was never shown, delivered to nobody,
        with nothing saying so.  Several asks are one answer — an operator
        clicking twice wanted the step stopped, not two steps.
        """
        if self.bounds.control is None:
            return False
        return bool(self.bounds.control.poll(only=(CANCEL_STEP,)))

    # ── being asked to stop, and running out of clock ───────────────────

    @staticmethod
    def _stopped(transcript: MissionTranscript,
                 stop: Tuple[str, Optional[BudgetExhausted], str],
                 ) -> MissionTranscript:
        """Write a :meth:`Bounds.stop` verdict onto the transcript and hand it
        back."""
        transcript.outcome, transcript.budget, transcript.reason = stop
        return transcript

    @staticmethod
    def _no_time_to_call(
            name: str, stop: Tuple[str, Optional[BudgetExhausted], str]) -> str:
        """What a step that proposed a tool and never ran it says about itself.

        On the step rather than only in the outcome, because the step is
        what a transcript prints and what an operator reads: a proposal
        with no result beside it looks like a tool that failed silently,
        and this is the sentence that says it was never called at all.
        """
        why = (f"the mission was cancelled" if stop[2] == CANCELLED else
               f"the mission's {stop[1].which} budget ran out")
        return (f"{name} was proposed and NOT called: {why} before the "
                f"call could be dispatched.")

    def _deadline_ceiling(self) -> Dict[str, Any]:
        """``{"deadline_s": …}`` when there is a clock and the bus takes one.

        Empty otherwise, and empty is the ordinary case: a mission with no
        wall clock passes nothing, so a run that behaved one way before
        this parameter existed behaves that way still — including a
        caller's fake bus, which never sees a keyword it did not expect
        unless that caller asked for a deadline.

        The floor is zero and not the true remaining figure: a negative
        ceiling is a caller telling a subprocess layer to run for minus
        two seconds, and what that means is the subprocess layer's guess.
        This loop's own check has already refused to get here with nothing
        left; zero is the honest way to say "and not a second more".
        """
        if self.bounds.deadline is None or not self._bus_takes_deadline:
            return {}
        remaining = self.bounds.deadline.remaining()
        if remaining is None:
            return {}
        return {"deadline_s": max(0.0, remaining)}

    def _ground(self, answer: str, repairs: int, *,
                evidence: Optional[Sequence[str]] = None,
                called: Optional[Sequence[str]] = None,
                ) -> Optional[GroundingReport]:
        """Validate the answer, or ``None`` when nothing is configured.

        *evidence* and *called* default to this run's own result store,
        which is every direct mission.  A staged turn names its own: its
        answer is written over what five sub-missions read, and a claim to
        have used a tool is true if *any* step used it, so neither fact is
        in one store.  The DECISIONS are the same either way — a check that
        could not run is a report with no opinion, and it must not be read
        as a pass — and that is what this method is the owner of.
        """
        if self.personality.grounding is None:
            return None
        report = self.personality.grounding.validate(
            answer,
            self.results.evidence_texts() if evidence is None else evidence,
            # Which tools this run dispatched, from the store that recorded
            # them — the plane-claim check's evidence, and the one place
            # that fact lives. See `MissionResultStore.called_tools`.
            called=(self.results.called_tools(self.run_id if self.store.task is not None else None)
                    if called is None
                    else called),
            # And HOW MANY dispatches there were, which is a different fact
            # from the list above: that one is distinct names, and the
            # staged path hands in the union of several stores'. `None` —
            # what a caller that named its own `called` gets — means nobody
            # said, and `SubjectGroundingCheck` reports no opinion rather
            # than reading it as a run that called nothing. The direct
            # path's store IS the count, one entry per dispatch.
            calls=(self.results.dispatch_count(self.run_id if self.store.task is not None else None)
                   if called is None else None))
        # Reshaped, always, and with the run's own repair count on it. Two
        # facts ride out of here: what the checks said, which is
        # `results`, and how many repair turns this answer has already
        # cost, which the validator has no way to know. A report that says
        # `repairs: 0` after a repair turn is a `grounding` record that
        # understates the work — and a caller that fixed that itself was
        # the second owner of it. `caveat` is deliberately dropped: it is a
        # fact about the RUN, written by `_caveated` at the one moment it
        # becomes true.
        #
        # A report where every check said it could not run comes back the
        # same way, and it must not be read as a pass — `ran` is False on
        # it, and it is kept on the transcript for exactly that reason.
        return GroundingReport(results=report.results, repairs=repairs)

    # ── parsing ─────────────────────────────────────────────────────────

    @staticmethod
    def _parse(reply: str, calls: Sequence[Dict[str, Any]] = ()):
        """Return ``(decision, problem)``; exactly one is truthy.

        The envelope first, and then four ways a model can have decided
        something while writing it down badly.  Every one of them was read
        off a live TAIPAN mission pane on 6 September 2026, and the run
        that motivated the whole method is 21:13:26Z: asked which APEX
        tools it had, the model wrote the six ``mcp.apex_*`` names in
        plain prose — the complete, correct answer — and this parser threw
        it away with *that was not valid JSON*, three times, until the
        supervisor called the run stuck.  An analyst was handed nothing
        for an answer the model had already written.

        So, in order:

        * a fence and a harmony **channel marker** come off, because
          ``final{"answer": …}`` is the object it plainly is;
        * an envelope EMBEDDED in commentary is taken — the model decided,
          and then explained itself around the decision;
        * a turn that carried NATIVE ``tool_calls`` while its text was
          prose is a dispatch, not an answer.  This is the other live
          shape (21:15:02Z): the reasoning went to ``content`` and a
          perfectly good ``mcp.web_search`` call went to ``tool_calls``,
          which this protocol used to discard.  Taken before the prose
          rule below, or a run serves its own scratchpad as a finding;
        * and anything else that has TEXT is an answer.  "Let the answers
          breathe" is the ruling this implements: a model that talks in
          prose has answered, and the loop's job is to deliver it rather
          than to bill an analyst for four turns of protocol correction.

        Only an EMPTY reply is a problem now, and the caller asks again
        once.  There is nothing there to deliver and nothing to dispatch,
        so it is the one case where going back around can add something.

        The envelope is read before the native calls, and the order only
        decides a turn where the two DISAGREE.  A model that wrote
        ``{"answer": …}`` in its text has finished, and a stale call left
        beside it must not send a finished run off to dispatch something;
        a model whose text is reasoning has written no envelope for this
        branch to find, so its native call is reached on the next one.
        """
        text = strip_envelope(reply)
        decision: Any = None
        if text:
            try:
                decision = json.loads(text)
            except json.JSONDecodeError:
                decision = first_json_object(text)
        if isinstance(decision, dict) and (
                "answer" in decision or "tool" in decision):
            return decision, None

        for call in calls:
            name = str(call.get("name") or "").strip()
            if not name:
                continue
            arguments = call.get("arguments")
            if not isinstance(arguments, dict) or (
                    not arguments and not call.get("shaped", True)):
                # A provider that sent `arguments` as a JSON STRING, which
                # is the OpenAI wire shape and what `_read_tool_calls`
                # keeps verbatim under `raw` when it could not shape it.
                # An unparseable one is a call with no arguments, not a
                # refusal: the dispatch below tells the model what the
                # tool actually wanted.
                parsed = first_json_object(str(call.get("raw") or ""))
                arguments = parsed if isinstance(parsed, dict) else {}
            return {"tool": name, "arguments": dict(arguments)}, None

        if text:
            return {"answer": text}, None
        return None, "Empty reply. Reply with one JSON object."

    def _render_result(self, name: str, result: Any, handle: str = "",
                       already: Any = None):
        """``(what the model is shown, whether it was cut down)``.

        *already* is an earlier result of this exact call with these exact
        bytes, when there is one.  See
        :meth:`~core.runtime.results.MissionResultStore.first_identical`:
        the call is made and recorded either way, and only the paste into
        the transcript is collapsed, so a poll that returned something new
        is still shown in full while a re-fetch of an unchanged view costs
        one line instead of thirty-three thousand characters.
        """
        if result.exit_code == 0:
            if already is not None:
                return self._say_it_is_unchanged(name, already), False
            body, truncated = self._bound(result.stdout or "(no output)", handle)
            return f"Result of {name} (ok):\n{body}", truncated
        body, truncated = self._bound(
            result.stderr or result.stdout or "(no detail)", handle,
        )
        return (
            f"Result of {name} (refused, exit {result.exit_code}):\n{body}\n"
            f"Do not retry the same call unchanged."
        ), truncated

    @staticmethod
    def _near_miss(name: str, offered: Sequence[str]) -> str:
        """The offered tool *name* was probably trying to be, or ``""``.

        Not fuzzy matching.  The recorded failures are all one shape — the
        right tool under a different **namespace convention** — and a
        deliberately narrow rule catches them without ever proposing a
        genuinely different tool, which is the way a helpful suggestion
        becomes a wrong call the model makes confidently.

        Measured 10 August 2026: one prompt carried three spellings of one
        tool.  ``mcp.catalog_search_assets`` is the dispatch name, the
        catalogue prose says ``catalog.search_assets``, and the skill prose
        says bare ``catalog_search_assets``.  A mission emitted the bare
        form, spent a turn on ``reply_rejected``, and spent a second turn
        on a repair that guessed wrong — because the refusal listed the
        whole catalogue and never said *which* entry the model had nearly
        typed.

        The comparison is :func:`~core.tools.descriptors.tool_key` — the
        harness's one answer to *"are these the same tool"*, shared with
        ``SkillManifest.resolve`` and with the grounding checks' ignore
        rule, because three private copies of that question is the
        three-spellings defect one level up.  So
        ``catalog_search_assets``, ``catalog.search_assets`` and
        ``mcp.catalog_search_assets`` all reduce together, and a suffix
        match catches an unqualified name against its namespaced form.  A
        name that reduces to two offered tools proposes neither: an
        ambiguous suggestion is a coin flip the model cannot see it is
        taking.
        """
        matches = [c for c in offered if same_tool(c, name)]
        return matches[0] if len(matches) == 1 else ""

    def _no_such_tool(self, name: str, offered: Sequence[str]) -> str:
        """The refusal for a tool this mission does not offer.

        Leads with the near miss when there is one.  The catalogue still
        follows it, because a model that meant a different tool entirely
        needs to see the set — but a refusal whose first line is the
        answer is the one that costs a single turn instead of three.
        """
        listed = ", ".join(offered) or "(none)"
        near = self._near_miss(name, offered)
        if near:
            return (
                f"There is no tool named {name!r} in this mission. You almost "
                f"certainly mean {near!r} — that is the same tool under the "
                f"name this deployment dispatches it by. Spell it exactly as "
                f"{near!r}. The full set is: {listed}."
            )
        return (
            f"There is no tool named {name!r} in this mission. "
            f"Choose one of: {listed}."
        )

    def _say_it_is_unchanged(self, name: str, already: Any) -> str:
        """The one line an unchanged re-fetch is worth, and what to do next.

        Written as a teaching refusal rather than a bare notice.  The
        measured lesson of 10 August is that the platform's own refusal
        text taught a 20B model a rule verbatim at the turn it bound,
        while the same rule 2,000 tokens upstream in a persona did
        nothing.  A model that re-fetched a view has not understood that
        the whole of it is already addressable, so this is the moment to
        say so — with the handle, and with the call spelled out.
        """
        where = (
            f' Call {self.plane.store_tool}(handle="{already.handle}", '
            'path="...") '
            f"to read any field of it — the whole result is there, including "
            f"the parts the transcript truncated."
            if self.plane.store_tool else
            " Re-read it in the transcript above."
        )
        return (
            f"Result of {name} (ok): byte-for-byte identical to "
            f"{already.handle}, which you already received in this mission. "
            f"It is not shown again.{where} Calling {name} with the same "
            f"arguments will keep returning this."
        )

    def _bound(self, body: str, handle: str = ""):
        """Head and tail of *body*, with a marker naming the store.

        The cut itself belongs to :func:`core.bounding.bound_result`,
        which every path that bounds a tool result now shares.  What is
        the mission's own is the clause the marker ends with: when this
        run has a store, a truncated result is not a loss but a
        redirection, and the sentence that says so spells out the call —
        the recorded lesson is that a refusal at the turn it binds
        teaches a small model a rule that the same rule 2,000 tokens
        upstream in a persona does not.
        """
        where = (
            f" The whole result is stored as {handle}: call "
            f'{self.plane.store_tool}(handle="{handle}", path="...") '
            f'for one field, or {self.plane.store_tool}(handle="{handle}", '
            'lines="120-140") — also offset/limit, or grep — for part of '
            "the text."
            if handle and self.plane.store_tool else
            " The rest is not retrievable in this mission."
        )
        return bound_result(body, self.bounds.max_result_bytes, where=where)
