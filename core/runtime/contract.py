# core/runtime/contract.py — the seam between this harness and whoever runs it

"""What a consumer may rely on, written down as data rather than as habit.

This harness is run by other programs.  TAIPAN spawns ``judais --mission``,
reads the NDJSON off an inherited descriptor, and renders it to an analyst;
it pins a release of this repo and moves at its own pace.  Everything such a
consumer needs to know used to be *convention* — nine names in a docstring,
outcome words scattered through the loop, a ``repairing`` field nobody had
written down, and an exit contract that existed only as the reading habits of
the code on the far end of the pipe.  Convention is fine while one person
holds both halves.  It stops being fine the moment the halves have separate
release cycles, which is now.

So the seam is **this module**, and it is data:

* :data:`EVENTS` — the closed vocabulary of record types;
* :data:`FIELDS` — what each record type always carries, verified against the
  emitters rather than against the prose that describes them;
* :data:`OPTIONAL` — fields a record may carry and a consumer must not require,
  including :data:`COMMON_OPTIONAL`, the ones every event may carry;
* :data:`OUTCOMES` — every word ``mission_finished`` can say;
* :data:`CLI_FLAGS` and :data:`ENV_VARS` — the surface a consumer spawns us by;
* :data:`EXIT_CONTRACT` — what "the mission is over" means, including when it
  is over because something went wrong;
* :func:`conforms` — a pure stdlib check a consumer imports and runs against a
  stream it just read, so "the harness changed" is a failing assertion in
  somebody's test suite rather than a blank pane on a Tuesday.

**The compatibility rule.**  :data:`SCHEMA_VERSION` is carried on every
``mission_started``.

* Adding an event, or adding an optional field to an existing event, is a
  **minor** change and does not bump it.  That is safe because a consumer
  drops record types it does not know — TAIPAN's ``bridge.READS`` is a
  frozenset and anything outside it is discarded silently, with a test that
  fails when this repo declares something new so the shrug is a decision
  somebody made rather than a frame nobody noticed.
* Renaming a field, removing one, moving one out of :data:`FIELDS`, or
  changing what an existing required field means is a **breaking** change and
  **bumps** :data:`SCHEMA_VERSION`.  A consumer that pins
  ``contract.SCHEMA_VERSION == 1`` finds out at import, which is the only
  moment at which finding out is cheap.

Nothing here imports anything this repo owns, and nothing here imports outside
the standard library.  A consumer vendoring this one file gets the whole seam.
"""

from __future__ import annotations

from types import MappingProxyType
from typing import Any, Dict, List, Mapping

__all__ = [
    "SCHEMA_VERSION", "EVENTS", "FIELDS", "OPTIONAL", "COMMON_OPTIONAL",
    "OUTCOMES",
    "CLI_FLAGS", "ENV_VARS", "EXIT_CONTRACT", "conforms",
    "MISSION_STARTED", "STEP_STARTED", "REPLY_REJECTED", "TOOL_CALL",
    "TOOL_RESULT", "GATE_REQUESTED", "ANSWER_DELTA", "ANSWER", "GROUNDING",
    "MISSION_FINISHED", "MODEL_STATE", "MODEL_STATES",
]


#: The version of everything below.  Carried on ``mission_started`` so a
#: consumer reads it off the stream rather than off the package metadata of
#: whatever happened to be installed on the host that spawned us.
SCHEMA_VERSION = 1


# ── the vocabulary ───────────────────────────────────────────────────────────
#
# The names live here rather than in `mission_stream`, which imports them back,
# because a stream is one way to carry these records and this is what they ARE.
# A caller supplying its own observer — a queue, a websocket, a test — speaks
# the same vocabulary without going near NDJSON.

#: The mission has begun.  ``objective``, ``catalogue`` (the tool names the
#: model was offered, in order), ``gated`` (offered but needing a person),
#: ``max_steps`` (the operator's step ceiling, or **0** for the default,
#: which is no ceiling), ``history`` (how many prior conversation turns were
#: seeded ahead of the objective — a count, so a watcher can tell a continued
#: conversation from a cold start without the turns travelling twice), and
#: ``schema_version``.
#:
#: It carries no ``plan``, and a staged mission's is not late in arriving so
#: much as not yet drawn: this record is emitted before the first call to the
#: model, and on ``--swarm`` the router and the planner are both such calls.
#: See :data:`STEP_STARTED` and the ``silence`` clause of
#: :data:`EXIT_CONTRACT`.
MISSION_STARTED = "mission_started"

#: A step of the plan/act loop is about to ask the model.  ``index``, and
#: ``compacted`` on the steps where the conversation had to be shortened to
#: fit the model's context window; see :data:`OPTIONAL`.
#:
#: A staged (``--swarm``) mission adds ``plan`` to the first one each plan
#: produces — the plan as drawn, and again as redrawn, on the first step it
#: is about to be worked through.  See :data:`OPTIONAL`.
#:
#: It also carries ``injected`` on a step the operator spoke into over the
#: run's control channel: the instructions that were put in front of the
#: model for **this** step, in the order they were sent.  See
#: :data:`OPTIONAL`.
#:
#: And ``review`` on the step that follows a supervisor review turn — this
#: harness bounds a mission by watching for repetition rather than by
#: counting turns, and that field is the record of the watcher having asked
#: the model what a pattern means.  A ``nudge`` verdict also arrives as
#: ``injected`` on the same record, because the note is delivered the way an
#: operator's instruction is.  See :data:`OPTIONAL`.
STEP_STARTED = "step_started"

#: The model's reply was not a decision this loop could act on — unparseable,
#: not an object, no ``tool`` and no ``answer``, or a tool nobody offers.
#: ``index``, ``problem`` (the sentence handed back to the model), ``tool`` when
#: one was named.  A recorded step, never a crash, and never a guess at intent.
#:
#: It follows a call to the model, so it may carry ``usage`` — what that call
#: cost.  A rejected reply is still a billed reply, and a run whose ledger
#: counted only the calls that worked would under-report exactly the runs that
#: went badly.  See :data:`OPTIONAL`.
REPLY_REJECTED = "reply_rejected"

#: The model named a tool and the loop is about to dispatch it.  ``index``,
#: ``tool``, ``arguments``.  **Emitted before the call**, which is what lets a
#: watcher show what is about to happen rather than only what happened.
#:
#: It may carry ``usage`` — what the model call that *chose* this tool cost —
#: and ``call``, which call of this step it is when the model asked for
#: several in one turn.  See :data:`OPTIONAL`.
TOOL_CALL = "tool_call"

#: The bus answered.  ``index``, ``tool``, ``arguments``, ``ok``, ``exit_code``,
#: ``output`` (stdout, whole — bounding is what the *model* is shown, not what a
#: watcher is), ``error`` (stderr), ``handle`` (the mission store's handle for
#: the full result), ``truncated``.
#:
#: It may carry ``call`` — which call of the step this is, when the step made
#: more than one.  See :data:`OPTIONAL`.
TOOL_RESULT = "tool_result"

#: The model named a tool this deployment offers **and gates**: the call was not
#: made, and it will not be made unless somebody says so.  ``index``, ``tool``,
#: ``arguments``, ``reason``.  The mission ends here — see
#: :data:`~core.runtime.mission.AWAITING_APPROVAL`.
#:
#: The arguments travel verbatim, because what a person approves has to be the
#: bytes that would run.
#:
#: ``approval_id`` when this deployment keeps durable approval records: the
#: name of the file the request was written to, which is what a decision is
#: addressed to afterwards.  See :data:`OPTIONAL`.
GATE_REQUESTED = "gate_requested"

#: A piece of the answer, while the model is still writing it.  ``index``
#: (the step whose model call is producing it), ``part`` (0-based ordinal
#: within that call's answer) and ``text`` (the fragment).  Concatenating
#: ``text`` over ``part`` in order gives the answer AS STREAMED.
#:
#: **Provisional, and replaced rather than completed.**  The
#: :data:`ANSWER` record that follows is the authority and is **always**
#: emitted — never suppressed because the deltas happened to add up to the
#: same string — so a consumer renders the fragments as they arrive and
#: then replaces the lot with ``answer.text``.  That is not belt and
#: braces: the deltas are decoded out of a half-written reply, the answer
#: is read out of the finished one, and only the second has been through
#: the grounding path that may append a caveat to it.
#:
#: **Zero of them is normal.**  A backend that does not stream, a run
#: started with ``--no-stream`` or ``MISSION_STREAM=off``, a turn that
#: called a tool instead of answering, a library caller whose ``chat_fn``
#: returns a string — all of them produce an ``answer`` with no deltas
#: before it, which is exactly the stream every consumer read before this
#: event existed.  Adding one is a **minor** change by the compatibility
#: rule at the top of this module and does not bump
#: :data:`SCHEMA_VERSION`; a consumer that has never heard of it drops the
#: records and renders what it always rendered.
#:
#: ``part`` restarts at 0 for **every model call**.  A step is one call, so
#: in practice it restarts every step; a grounding repair turn is a further
#: step with its own ``index`` and streams again from part 0. The last
#: ``answer`` wins.  A consumer holding provisional text keys it by
#: ``index`` and clears it on the next :data:`STEP_STARTED` — a turn whose
#: reply was rejected, or whose ``mission_answer`` was ignored because it
#: came alongside tool calls, leaves fragments behind that no ``answer``
#: will ever replace.
#:
#: Each fragment is scrubbed by :func:`core.redact.scrub_record` like every
#: other ``text`` on this stream, and scrubbed **per fragment**: a
#: credential split across two deltas is not recognisable in either half,
#: so the fragments are for display and the ``answer`` record is what a
#: consumer keeps, logs or forwards.
#:
#: A staged (``--swarm``) turn emits none of these for its sub-missions,
#: exactly as it emits none of their ``answer`` records: a sub-mission's
#: answer is not the mission's.  The synthesized answer arrives whole, as
#: one ``answer``.
ANSWER_DELTA = "answer_delta"

#: The model finished.  ``text`` and ``outcome``.  One event, after any
#: grounding repair turns, carrying exactly what
#: :attr:`MissionTranscript.answer` will carry — ``outcome`` beside it because
#: an answer that came out of a caveat path is a different thing to render
#: than one that did not, and a consumer should not have to wait for
#: ``mission_finished`` to find out which it is holding.
#:
#: It may carry ``usage`` — what the model call that wrote this text cost.  On
#: a repaired answer that is the repair turn's call and not the draft's, which
#: is the same rule everywhere: the per-call field on a record is the cost of
#: the call that produced the record.  See :data:`OPTIONAL`.
ANSWER = "answer"

#: What the grounding validator said, when one was configured.  ``ran``,
#: ``grounded``, ``verified``, ``repairs``, ``repairing``, ``caveat``,
#: ``unsupported``, ``silent``, ``uncited``, ``checks`` (``[{check, configured,
#: grounded, verdict, considered, minimum, unsupported, detail}]``).  Absent
#: entirely when no grammar was supplied — an absent report and a clean one are
#: different facts.
#:
#: ``repairing`` is true on the **interim** report emitted when the validator
#: caught something and the loop is spending a repair turn on it.  It exists
#: because a repair turn is a whole extra round-trip to the model and, from
#: outside, looks exactly like a stall; a consumer shows it as work in progress
#: and — this is the part that was convention until now — must **not** latch it
#: as the mission's verdict.  A repaired answer gets a second ``grounding``
#: with ``repairing`` false, and that one is the verdict.
#:
#: So are ``grounded`` and ``verified``.  The first says nothing unsupported
#: was found; the second says something was found to check at all.  A
#: consumer reading only ``grounded`` cannot tell an answer that cited three
#: things correctly from one that cited nothing — which is what six of the
#: first ten measured missions did.
GROUNDING = "grounding"

#: Terminal.  ``outcome`` — the transcript's own word, one of
#: :data:`OUTCOMES` — plus ``steps`` and ``max_steps``.  Both counts, because
#: they are only meaningful against each other: six steps of a stated
#: twenty-four is not an agent that ran out of room, and a consumer holding
#: only ``steps`` has no way to keep a reader from reading it as one.
#:
#: ``max_steps`` is **0 when the run had no step ceiling**, which is the
#: default: this harness imposes no step budget of its own, so the number is
#: an operator's or it is nothing.  A consumer rendering "6 of 0" wants "6
#: steps" instead, and the same zero rides
#: :data:`MISSION_STARTED`.
#:
#: It may carry ``usage``: the run's ledger — every model call this turn made,
#: summed — rather than one call's; ``budget`` when the outcome is
#: ``budget_exhausted``, naming which of the operator's ceilings was reached;
#: and ``reason`` when the run was cancelled or was wound up as stuck.  See
#: :data:`OPTIONAL`.
MISSION_FINISHED = "mission_finished"

#: Something is wrong with the **model**, and it is why nothing is
#: happening.  ``state`` — one of :data:`MODEL_STATES` — plus ``provider``
#: and ``model``, the two names for what was being asked.
#:
#: **A healthy call emits nothing.**  This event does not narrate a model
#: call; it explains a wait.  The steady pair — the request went out, the
#: reply came back — is already on the stream as ``step_started`` and then
#: ``tool_call`` or ``answer``, so a run against a model that answers
#: emits not one of these, and every stream ever recorded is the stream it
#: was.  What reaches a consumer is the six words of
#: :data:`core.runtime.backends.state.WAITING` — ``cold``, ``queued``,
#: ``loading``, ``streaming``, ``failed``, ``absent`` — and then
#: ``loaded`` when whatever they described is over.  ``asking`` is a word
#: the backends report and this stream never carries.
#:
#: ``streaming`` is the one of those six that is not a fault.  It says the
#: model answered and is **still** answering a long time later, with what
#: the harness watched go past — frames and characters — in ``detail``.
#: It exists because a call that trickles is otherwise invisible: the
#: first-byte instrument stands down the moment a token arrives, so before
#: this word a two-hundred-second completion was a hole in the stream
#: between ``step_started`` and nothing, which is what
#: ``evidence/diagnosis-v1.4.0-regression-2026-09-14.md`` spent six passes
#: reconstructing.  Said once per call, and closed by the ``loaded`` that
#: follows when the frames stop.
#:
#: It exists because a pane showing nothing for ninety seconds is showing
#: at least four different situations and an operator can act on none of
#: them.  ``ROADMAP.md`` §5.9: *queued is not loading, and a browser must
#: be able to say which*.  So the two are separated **by construction**
#: rather than by guess — ``loading`` is only ever the server's own answer
#: (a 503, with its body and its ``Retry-After``), and ``queued`` is only
#: ever said after the harness asked ``GET /models`` and was told the
#: model is there.  A silence with nothing loaded is ``cold``; a silence
#: with nothing listening is ``absent``.
#:
#: **De-duplicated, and a transition rather than a poll.**  The same word
#: twice running is one record — three refused connects inside one retry
#: budget say ``absent`` once — unless the server changed its
#: ``retry_after_s``, which is new information about the same state.  A
#: consumer therefore holds the last one it saw as current and clears it
#: on the ``loaded`` that follows.
#:
#: ``index`` — the step it happened in — is OPTIONAL and not required,
#: because a report is a fact about a **call** and not every call this
#: harness makes belongs to a numbered step.  Today the mission loop
#: watches its own calls and so the field is always there; the staged
#: path's router and synthesizer are calls that could report tomorrow
#: without a step to name.  See :data:`OPTIONAL` for the rest.
MODEL_STATE = "model_state"

#: The closed vocabulary, so a consumer can assert it knows all of them.
EVENTS: tuple[str, ...] = (
    MISSION_STARTED, STEP_STARTED, REPLY_REJECTED, TOOL_CALL, TOOL_RESULT,
    GATE_REQUESTED, ANSWER_DELTA, ANSWER, GROUNDING, MISSION_FINISHED,
    MODEL_STATE,
)

#: Every value ``model_state.state`` can carry — the eight words of
#: :data:`core.runtime.backends.state.STATES`, restated here as data for
#: the same reason :data:`OUTCOMES` is: a consumer vendoring this one file
#: gets the whole seam and must not have to import a backend package to
#: learn what a field can say.
#:
#: Eight declared, seven emitted.  ``asking`` is reported by the backends
#: and dropped by the emitter — see :data:`MODEL_STATE` — and it is
#: declared anyway because a closed set a consumer asserts should be the
#: set the harness *has*, not the subset today's emitter happens to use.
#: A test holds this equal to the backends' own tuple, so the two cannot
#: drift.
#:
#: ``streaming`` is the eighth and the newest, and **adding a value here is
#: additive**: it does not bump :data:`SCHEMA_VERSION`, for the reason a
#: new record type does not.  A consumer that has never heard of the word
#: meets it exactly where it already meets an unknown ``model_state``, and
#: this contract's answer there is *drop it*.  A consumer that asserts this
#: tuple against its own list will see it grow — that is the assertion
#: doing its job, not an incompatibility: render the word or ignore it, but
#: do not read the growth as a break.
MODEL_STATES: tuple[str, ...] = (
    "cold", "asking", "queued", "loading", "loaded", "streaming", "failed",
    "absent",
)


# ── what each record always carries ──────────────────────────────────────────

#: Required fields per event: present on **every** emission of that event, from
#: every path that emits it — the direct loop in :mod:`core.runtime.mission`
#: and the staged one in :mod:`core.runtime.swarm` alike.  A consumer may index
#: these without a default.  Read off the emitters, not off the prose: where
#: the two disagreed the prose was corrected, because what a consumer receives
#: is decided by ``_emit`` and not by a docstring.
FIELDS: dict[str, tuple[str, ...]] = {
    MISSION_STARTED: ("schema_version", "objective", "catalogue", "gated",
                      "max_steps", "history"),
    STEP_STARTED: ("index",),
    REPLY_REJECTED: ("index", "problem"),
    TOOL_CALL: ("index", "tool", "arguments"),
    TOOL_RESULT: ("index", "tool", "arguments", "ok", "exit_code", "output",
                  "error", "handle", "truncated"),
    GATE_REQUESTED: ("index", "tool", "arguments", "reason"),
    ANSWER_DELTA: ("index", "part", "text"),
    ANSWER: ("text", "outcome"),
    GROUNDING: ("ran", "grounded", "verified", "repairs", "repairing",
                "caveat", "unsupported", "silent", "uncited", "checks"),
    MISSION_FINISHED: ("outcome", "steps", "max_steps"),
    MODEL_STATE: ("state", "provider", "model"),
}

#: Fields **every** event may carry, whatever it is, merged into every entry
#: of :data:`OPTIONAL` below.  One owner: a field that belongs to no single
#: record type is declared once here rather than pasted into ten tuples, where
#: the tenth is the one somebody forgets.
#:
#: ``branch`` — which child run emitted this record, when a child did:
#: ``"direct"`` for the route a ``--swarm`` turn takes when its router says the
#: question needs no plan, and the **plan step's own id** (``"s1"``, ``"s2"``)
#: for each stage of a staged turn.  **Absent** on every record the mission
#: itself emitted, which is every record of every run without ``--swarm``.
#:
#: It exists because children can now run at the same time.  ``index`` is
#: allocated by the one observer under a lock and the durable log is appended
#: under another, so the stream is a single correctly-ordered sequence
#: whichever child spoke — and **a consumer that never heard of ``branch``
#: reads exactly that sequence**, which is the whole reason this is an
#: optional field rather than a schema bump.  A consumer that has heard of it
#: can demultiplex: group the records of one plan step, show two steps
#: progressing side by side, attribute a tool call to the stage that made it.
#:
#: **What a missing ``branch`` means, and what it does not.**  A record
#: without one was emitted by the mission itself.  On a run without
#: ``--swarm`` that is every record there is.  On a ``--swarm`` turn it is
#: the opening frame and nothing else: ``mission_started`` is the parent's,
#: because the router is itself a call to the model and the ``silence``
#: clause promises an opening ahead of the first one.
#:
#: The turn's ``answer``, ``grounding`` and ``mission_finished`` are the
#: **turn's** — they belong to the mission and not to any step of it — but
#: on the route a router sends straight through they are emitted by the
#: direct child and carry ``branch: "direct"``.  That is not a step of a
#: plan and it is not a fragment of the answer: ``direct`` **is** the
#: mission's own answer, routed direct, and a consumer showing the turn's
#: result must read it as such.  A consumer that groups by ``branch`` and
#: renders each group as a sub-agent will render the whole answer of an
#: unplanned turn as a sub-agent's — so the rule is: ``direct`` is the
#: turn; a plan step id (``"s1"``, ``"s2"``) is a step of it.
COMMON_OPTIONAL: tuple[str, ...] = ("branch",)

#: What each event may carry **of its own**, before :data:`COMMON_OPTIONAL` is
#: merged in.  Read :data:`OPTIONAL`, which is the whole answer; this is the
#: per-event half of it and is kept separate only so that the common half has
#: one owner.
_OWN_OPTIONAL: dict[str, tuple[str, ...]] = {
    #: ``sandbox`` — ``"bwrap"`` or ``"none"``, the isolation the tool
    #: subprocesses of this mission ran under.  ``"bwrap"`` is write
    #: isolation with the network denied unless a tool declared it and the
    #: child's environment stripped to a small allow-list; ``"none"`` is no
    #: isolation, reached only by an explicit opt-out or a host without
    #: bubblewrap.  It is the framework's default-safe choice announced on
    #: the opening frame so a consumer knows what a call was run under
    #: without inferring it from the host — and it describes the subprocess
    #: plane only: an in-process MCP tool dispatches inside this process and
    #: touches no sandbox whatever this says.  Optional because a consumer
    #: from before it existed must still read the record; present on both the
    #: direct and the staged path.
    #:
    #: ``profile`` — the capability profile the run is governed by, one of
    #: :class:`~core.contracts.schemas.ProfileMode`'s values (``safe``,
    #: ``dev``, ``research``, ``ops``, ``god``).  The enum is the owner of
    #: that list and this comment quotes it; a value added there is a new
    #: word on an OPTIONAL field, which a consumer already reads with a
    #: default, so it is a documentation line and not a schema change.
    #: Deny-by-default means ``safe`` unless
    #: ``--profile`` / ``JUDAIS_LOBI_PROFILE`` opted up, and a watcher reading
    #: the opening frame can see which — a ``safe`` mission and a ``god`` one
    #: are otherwise indistinguishable on the wire.  Absent (not ``null``)
    #: when the bus was built from a raw capability engine that never recorded
    #: a profile name, so it is read with a default like every OPTIONAL field.
    #:
    #: ``audit_ref`` — the path of the append-only JSONL file this run's
    #: tool dispatches are being recorded in, or ``null`` when auditing was
    #: turned off explicitly (``JUDAIS_LOBI_AUDIT=off``).  A **string or
    #: null**, and the null is the point: a consumer that finds no audit
    #: file has to guess whether the harness failed to write one or was
    #: told not to, and only one of those is somebody's decision.
    #:
    #: A path on the host that spawned us and not a URL: what a consumer
    #: does with it — fetch it, show it to an operator, ignore it — is the
    #: consumer's business.  It names the file for the whole process, so
    #: the same string arrives on every mission that process runs.
    #: ``run_id`` — the id of the durable transcript this mission is
    #: being recorded in: one directory per run under
    #: ``.judais-lobi/runs/`` (moved or silenced by ``JUDAIS_LOBI_RUNS``),
    #: holding an fsync'd append-only ``events.jsonl`` of every record on
    #: this stream and a ``meta.json`` beside it.  A consumer that wants
    #: to replay a mission, resume one, or find out whether a mission it
    #: lost the pipe to ever finished needs the id: the alternative is
    #: guessing a directory name off a timestamp.
    #:
    #: **Absent, not null**, when nothing is being recorded — persistence
    #: turned off in as many words, or a library caller that passed no
    #: store — so a consumer reads it with a default like every OPTIONAL
    #: field.  The log holds the same records this stream carries, in the
    #: same order, each wrapped in a ``{seq, at, record}`` envelope; the
    #: envelope is the store's numbering and never travels on the wire.
    #: A log whose last record is ``mission_finished`` is a run that
    #: closed; a log without one is an orphan.
    #:
    #: ``protocol`` — how the model was asked to decide, and it appears
    #: **only when that is not the default**: ``"native"`` for a run
    #: started with ``--protocol native``, absent for every other run,
    #: which a consumer reads as ``"json"``.  Absence is the point — it is
    #: what keeps every stream ever recorded byte-identical while the
    #: field is added — and it is the same rule ``reason`` and ``budget``
    #: follow: a field states a fact only when there is one to state.
    #:
    #: Under ``json`` the model writes one JSON object per reply and this
    #: harness parses it.  Under ``native`` the request declares the
    #: offered tools as functions plus a synthetic ``mission_answer``, asks
    #: for ``tool_choice="required"`` and ``parallel_tool_calls=true``, and
    #: the reply is read out of the provider's own ``tool_calls`` — so a
    #: reply that does not parse, and a tool name nobody offers, are
    #: unrepresentable rather than caught.  What a consumer sees change:
    #: one turn may produce several ``tool_call``/``tool_result`` pairs
    #: under one ``index``, distinguished by ``call``.
    #:
    #: ``granted`` — ``["http.read", …]``, the scopes an operator
    #: pre-authorised for this run with ``--grant``, sorted, and **absent**
    #: on every run nobody widened — which is nearly every run, so a
    #: consumer that has never heard of it reads the stream it always read.
    #:
    #: It is here because ``profile`` stopped being the whole answer to
    #: "what may this run do" the moment a scope could be added beside it.
    #: A watcher rendering a run's authority reads both: the profile is the
    #: floor a deployment set, and this is what somebody typed on top of it.
    #: A grant widens *scopes* only — the sandbox named by ``sandbox`` and
    #: the tools named by ``gated`` are unaffected, and a scope a campaign
    #: step is narrowed past is still refused, naming the grant.
    MISSION_STARTED: ("sandbox", "profile", "audit_ref", "run_id",
                      "protocol", "granted", "history_checkpoint"),
    #: ``plan`` — ``[{id, goal, rung}]``, the staged mission's plan, on the
    #: first ``step_started`` that plan produces.  Absent on a direct
    #: mission, which has no plan to show, and absent on every later step.
    #:
    #: It rode ``mission_started`` until the silence clause was made true of
    #: the staged path as well: that record is now emitted before triage,
    #: which is itself a model call, and a plan cannot travel on a record
    #: written before anything asked for one.  Moving an OPTIONAL field is a
    #: minor change — a consumer reads it with a default or it was never
    #: reading it as optional.
    #:
    #: ``compacted`` — ``{dropped_turns, dropped_messages, freed_chars,
    #: tokens_before, tokens_after, limit_tokens, profile, dropped_results}``,
    #: present only on the steps where older tool round-trips had to be dropped from the
    #: conversation to keep it inside the model's context window.  Absent on
    #: every other step, and absent for the whole run when the caller
    #: supplied no window.
    #:
    #: It is on the stream because the alternative is the failure it
    #: prevents: an agent whose earlier evidence quietly left its prompt
    #: looks, from outside, exactly like an agent that had it all along.
    #: Nothing is lost to the *run* — ``tool_result`` already carried the
    #: whole of every result, the mission's store still holds them, and the
    #: grounding validator reads the store rather than the conversation.
    #: The counts are per step and not a running total; a consumer wanting
    #: the run's total adds them up.
    #:
    #: ``resumed`` — ``{from_seq, steps_replayed}``, on the **first**
    #: ``step_started`` of a stretch that continues an earlier one
    #: (``--mission --resume <run-id>``), and on no other record of the run.
    #:
    #: It is here rather than on a second ``mission_started`` because a
    #: resumed run is the *same* mission: one objective, one catalogue, one
    #: ``run_id``, one log.  A consumer reading the whole log of a run
    #: resumed twice would otherwise find three openings for one mission
    #: and render three of them; and a follower holding a cursor is past
    #: the opening already, so the frame would be one it never receives.
    #: ``step_started`` is the next record such a follower *will* receive
    #: and the first moment at which the resumption is true.
    #:
    #: ``from_seq`` is the envelope ``seq`` the log had reached when the
    #: run was reopened — where the earlier half ends, so a consumer that
    #: joined late can fetch exactly that half.  ``steps_replayed`` is how
    #: many steps were rebuilt from it, so the ``index`` on this record —
    #: which continues the earlier numbering rather than starting again —
    #: is not read as a gap.  A run resumed with nothing left of its step
    #: budget emits no ``step_started`` at all and therefore no ``resumed``:
    #: it goes straight to ``mission_finished`` with ``budget_exhausted``.
    #:
    #: ``injected`` — ``["…", …]``, the operator instructions delivered on
    #: this run's control channel (``--control``) and put in front of the
    #: model as user turns immediately before **this** step's call, in the
    #: order they were sent.  Absent on every step nobody spoke into, which
    #: is every step of every run without a channel, so a consumer that has
    #: never heard of it reads the stream it always read.
    #:
    #: It is on the stream for the reason ``compacted`` is: an agent whose
    #: conversation gained a turn nobody can see, from outside, looks
    #: exactly like an agent that changed its mind. A consumer renders it
    #: as what it is — somebody talked to the run — and it is the only
    #: record that a control command was acted on, because commands
    #: coming *in* are not events going *out*.
    #: ``catalogue`` — ``["mcp.echo", …]``, the whole set of tool names the
    #: model may name **from this step on**, and present only on a step where
    #: that set CHANGED.  A server may register a tool mid-run and notify
    #: (``notifications/tools/list_changed``); where the mission's closed set
    #: allows the new name, it joins, the catalogue in the system turn is
    #: re-rendered, and this field says so.  Absent on every other step —
    #: which is every step of every run whose plane held still — so the set
    #: named by ``mission_started.catalogue`` remains correct until a
    #: ``step_started`` replaces it.
    #:
    #: The whole list and not a delta: a consumer holding a set should be
    #: able to replace it rather than do arithmetic on it, and a consumer
    #: that joined late has no earlier list to apply a delta to.
    #: ``review`` — ``{signal, verdict, reviews_left}`` and ``note`` when
    #: the verdict carries one, present on the step that **follows a
    #: supervisor review turn** and on no other.
    #:
    #: This harness imposes no step budget (``max_steps`` is an operator's
    #: optional ceiling and ``0`` means there is none), so what catches a
    #: run that is going nowhere is a watcher rather than a count.  It
    #: notices a repetition — the same call returning the same result, a
    #: run of rejected replies, steps with no new evidence, an A-B-A-B
    #: oscillation — and asks the model what the pattern means.  This field
    #: is the record that it did.
    #:
    #: ``signal`` is which pattern fired; the words are
    #: :data:`core.runtime.supervisor.SIGNALS` and a consumer should render
    #: an unknown one rather than assert the set, because a signal added
    #: later is a minor change like this field was.  ``verdict`` is one of
    #: ``progressing`` (a false alarm — nothing happened, and the field is
    #: here to say that something looked wrong and was judged fine),
    #: ``nudge`` (the note was put in front of the model as a user turn, so
    #: this step also carries ``injected``), ``stuck`` (this step is the
    #: run's last: it is being asked for its best answer, and
    #: ``mission_finished`` will say ``reason: "stuck"``) and — on a staged
    #: turn only — ``replan`` (the plan is redrawn, so this step also
    #: carries ``plan``).  ``reviews_left`` is how many reviews the run has
    #: after this one, which is the difference between a run being helped
    #: and a run about to be wound up.
    #:
    #: Absent on every step of every run nothing looked wrong in, which is
    #: nearly every step of nearly every run, so a consumer that has never
    #: heard of it reads the stream it always read.
    #: ``artifacts`` — ``{"in": ["figures.json"], "out": ["report.md"]}``,
    #: the files a **campaign** step was handed and the files it owes,
    #: present on the first ``step_started`` of each step of a campaign and
    #: on no other record.  Absent on every direct and every staged
    #: (``--swarm``) turn, which have no handoff to describe.
    #:
    #: A campaign is a plan of missions rather than a plan of steps: each
    #: step is a child run under its own skill and its own effective
    #: scopes, and what travels between two of them is a *file* rather than
    #: a summary — declared in the plan, copied into the child's
    #: ``handoff_in/`` before it starts and collected out of its
    #: ``handoff_out/`` after.  ``in`` is what was actually materialised
    #: (a declared input whose producer never wrote it does not appear) and
    #: ``out`` is what the plan says this step exports, before it has
    #: written any of them — so a consumer can render the contract of the
    #: step it is watching and not only its result.
    #:
    #: The campaign's own plan rides ``plan`` on the first step, exactly as
    #: a staged turn's does and in the same ``[{id, goal, rung}]`` shape,
    #: with ``rung`` naming the step's task template.  That is deliberate:
    #: a consumer already renders one, and a campaign is a parent over
    #: children like the swarm is.  ``branch`` says which step a record
    #: belongs to, as it does for a stage.
    STEP_STARTED: ("plan", "compacted", "resumed", "injected", "catalogue",
                   "review", "artifacts"),
    #: ``tool`` — the name the model wrote, when it wrote one.  Absent when
    #: the reply was rejected before a name could be read out of it.
    #:
    #: ``usage`` — see the block below.
    REPLY_REJECTED: ("tool", "usage"),
    #: ``usage`` — what the provider said the model call that produced this
    #: record cost: ``{prompt_tokens, completion_tokens, total_tokens}``, plus
    #: verbatim whatever else that provider's own ``usage`` object carried
    #: (``prompt_tokens_details`` with its cached-token breakdown, say).  It
    #: rides the three records that follow a model call — ``tool_call``,
    #: ``answer`` and ``reply_rejected`` — and is the cost of THAT call, not a
    #: running total.
    #:
    #: **``prompt_tokens`` here is one call's**, and it is the number to read
    #: when a turn is slow or a base prompt is suspected of having moved.
    #: The running total lives on ``mission_finished`` and nowhere else, so
    #: dividing that total by ``calls`` to recover a per-call figure is
    #: reading the wrong record: the per-call number is already on the three
    #: records above, and it is exact where the division is an average.  The
    #: calls this harness makes that produce none of those three records —
    #: a supervisor's review, a staged turn's router and synthesizer — are
    #: counted in the total and are the difference between the two, which
    #: is why the average and the per-call numbers do not reconcile.
    #:
    #: ``finish_reason`` joins the counts **only when the completion was cut
    #: short by a token ceiling** — ``length`` from an OpenAI-compatible
    #: server, ``max_tokens`` from the Anthropic Messages API — and carries
    #: the provider's own word for it.  It is the one key inside ``usage``
    #: that is not from the provider's ``usage`` object, and it is there
    #: because *2,306 completion tokens* and *2,306 completion tokens and
    #: then the ceiling* are different facts about the same call: a
    #: consumer that reads only the count has been told a truncated answer
    #: was a complete one.  **Absent on every call that ended on its own
    #: terms**, which is nearly all of them, so a stream where nothing was
    #: truncated is the stream it always was.  A consumer renders it as a
    #: warning beside the answer; it is never a failure, and the run's
    #: ``outcome`` is unchanged by it.
    #:
    #: **Absent, never zero, when the provider reported nothing.**  Local
    #: endpoints and stubs frequently report nothing, and three zeros would be
    #: a claim about a call rather than the absence of one.  A consumer
    #: metering on this must read it with a default and must not treat a
    #: missing field as free.  Nothing here is estimated: the only other token
    #: number in this harness is a characters-over-four estimate used to keep a
    #: prompt inside a window, and it deliberately never reaches this stream.
    #:
    #: A **field and not an event**, which was a decision and not an oversight.
    #: A ledger is exactly the kind of thing that wants its own record type,
    #: and a new record type is the one additive change a consumer cannot
    #: absorb quietly: the reference consumer asserts ``set(EVENTS)`` equals
    #: the set it reads, so a tenth event is a lockstep release on both sides
    #: for a number that fits in an existing frame.  An optional field is read
    #: with a default by a consumer that wants it and ignored by one that does
    #: not — the same route ``compacted`` and ``plan`` took.
    #:
    #: ``call`` — which call of this step, 0-based, in the order the model
    #: emitted them.  **Absent on the first call and absent for every call
    #: of a ``json`` run**, so a consumer that has never heard of it reads
    #: the stream it always read; present from the second call of a
    #: ``native`` turn, where one model turn may dispatch several tools.
    #:
    #: ``index`` still numbers the **model turn** and is what
    #: ``--mission-steps`` counts, so two records with the same ``index``
    #: and different ``call`` are two dispatches the model asked for in one
    #: breath — not two steps.  A call the harness refused before
    #: dispatching it (a schema violation, a name nobody offers) still uses
    #: up its ordinal: the number describes what the model emitted, not
    #: what ran, so a consumer counting gaps is reading a refusal and not a
    #: lost record.
    #:
    #: ``usage`` rides the FIRST record of a turn only, whichever record
    #: that is, because it is the cost of one model call and a turn that
    #: dispatched three tools did not pay for it three times.
    TOOL_CALL: ("usage", "call"),
    #: ``call`` — as on ``tool_call``, and the same ordinal: the pair
    #: belongs together and a consumer matching a result to its call under
    #: a shared ``index`` needs both halves numbered the same way.
    #: ``quoted_history`` — true only for a read of supplied conversation
    #: history, including a reread of that receipt. It records what was said,
    #: not verified evidence or new authority; replay preserves this distinction.
    #: ``receipt`` — optional v1 private-checkpoint reference. Ready carries
    #: id/digest/byte count/redaction status, never the payload or a filesystem
    #: path. Unavailable means execution succeeded or failed as reported but
    #: private checkpointing did not. Consumers may ignore the reference.
    #: ``redacted_receipt`` is true for a local reread derived from a redacted
    #: checkpoint, including repeated rereads. It is not unaltered evidence.
    TOOL_RESULT: ("call", "quoted_history", "receipt", "redacted_receipt"),
    #: ``usage`` — as above: the cost of the call that wrote ``text``.
    #:
    #: ``draft`` — ``true`` on the one ``answer`` a run emits **after** its
    #: outcome is already decided: a complete answer the model wrote, was
    #: sent back around by a grounding repair, and never replaced, handed
    #: over at the exit rather than dropped.  Its ``outcome`` is
    #: ``incomplete`` or ``budget_exhausted`` and not one of the answered
    #: words, which is deliberate — the run did stop early — so this field
    #: is how a consumer tells that answer from the answer of a run that
    #: finished.  Absent, never ``false``, on every ordinary answer.
    ANSWER: ("usage", "draft"),
    #: ``usage`` — the whole run's, and the only place a TOTAL appears:
    #: ``{prompt_tokens, completion_tokens, total_tokens, calls}``, where
    #: ``calls`` counts the model calls that **reported** usage rather than the
    #: calls that were made.  On ``--swarm`` it is one number for the turn —
    #: the router, the planner, every gate, the synthesizer and every
    #: sub-mission's own steps — and not the last sub-mission's.
    #:
    #: ``cost`` — ``{amount, currency}`` — appears inside it only when the
    #: deployment configured a price for the provider and model that ran
    #: (a ``pricing:`` block in ``.judais-lobi.yml``).  This repo ships no
    #: price list and must not: prices move, they differ per account, and a
    #: framework that quoted one would be quoting a figure it cannot know.
    #: Absent is the normal case, and a local endpoint has no cost unless
    #: somebody priced it.
    #:
    #: ``budget`` — ``{which, limit, spent}``, present **exactly when**
    #: ``outcome`` is ``budget_exhausted`` and absent on every other
    #: outcome.  ``which`` is one of ``"steps"``, ``"seconds"``,
    #: ``"bytes"``, ``"tokens"`` (:data:`core.budgets.WHICH`); ``limit`` is
    #: what the run was held to and ``spent`` is what it actually used,
    #: which are not always the same number — a wall clock is noticed a
    #: little after it runs out, and reporting the limit as the spend would
    #: hide by how much.
    #:
    #: The word alone was not enough.  ``budget_exhausted`` meant "out of
    #: steps" for as long as steps were the only budget, and a consumer
    #: reading it against ``max_steps`` was reading it correctly; the
    #: moment a mission could also run out of *seconds*, the same word
    #: covered two different problems with two different fixes — narrow the
    #: question, or find a faster endpoint. ``bytes`` and ``tokens`` are
    #: declared here and not yet emitted by anything: the vocabulary is
    #: closed now so that the ledger and the run store fill in a field a
    #: consumer was already told to expect.
    #:
    #: ``reason`` — why a run ended, when the outcome word does not say.
    #: Two values.
    #:
    #: ``"cancelled"``, beside ``outcome: "incomplete"``: somebody asked
    #: this run to wind up and it did, keeping its transcript and closing
    #: its own stream.  Cancellation is not a sixth :data:`OUTCOMES` word on
    #: purpose — a cancelled run *is* a run that stopped without an answer,
    #: which is what ``incomplete`` has always meant, and what it was
    #: missing is the reason.  A consumer that ignores this field renders a
    #: cancelled run exactly as it rendered one before the field existed.
    #:
    #: ``"stuck"``: the supervisor judged the run to be going in circles
    #: and wound it up (see ``review`` on :data:`STEP_STARTED`).  It may sit
    #: beside **any** outcome and most often sits beside ``answered`` or
    #: ``answered_with_caveat``, because a wound-up run is asked for its
    #: best answer with what it has and usually writes one.  That is the
    #: whole reason this is a field and not an outcome word: what the run
    #: produced and why it stopped producing are two facts, and folding
    #: them into one word would have made "stuck" mean "no answer".  A
    #: consumer that ignores it renders the answer, which is the right
    #: thing to render; one that reads it can say the answer was written
    #: under protest.
    #:
    #: ``elapsed_s`` — wall-clock seconds from the mission's first record to
    #: this one, on the harness's own clock (the one ``--mission-seconds``
    #: runs against).  Present on every ``mission_finished`` a run this
    #: harness started emits, direct and staged alike; a consumer prints it
    #: beside ``usage.total_tokens`` and reads both with a default.  Kept
    #: OUT of ``usage`` on purpose: that field is absent when the provider
    #: reported nothing, and elapsed time is known regardless.
    #:
    #: ``stopped_with_draft`` — ``true`` when this run ended without an
    #: answer of its own and handed over an abandoned draft instead (see
    #: ``draft`` on ``answer``).  On the finish record as well as on the
    #: answer because the two are read by different consumers: a pane
    #: reads the answer, and a run's metadata is read by whoever asks
    #: afterwards what this run actually delivered.  Absent, never
    #: ``false``.
    MISSION_FINISHED: ("task_state", "usage", "telemetry", "budget", "reason", "elapsed_s",
                       "stopped_with_draft"),
    #: ``approval_id`` — the id of the durable record this request was
    #: written to, when the deployment keeps them (it does by default;
    #: ``JUDAIS_LOBI_APPROVALS=none`` turns them off, and then this field is
    #: absent).  A gate is answered from outside the run that asked — a
    #: different process, sometimes a different day — so the request has to
    #: have a name that outlives the process, and this is it.
    #:
    #: What a consumer does with it: show it beside the proposed call, and
    #: carry it back on the turn that resumes, as ``--approval <id>``.  The
    #: decision itself is not made through this stream and is not made by
    #: this harness; only an approved, unspent record widens a later run's
    #: gated set, and it widens it by exactly one tool for exactly one run —
    #: which a consumer sees as that tool's ABSENCE from ``mission_started``'s
    #: ``gated``, not as a field of its own.
    #:
    #: Absent — not ``null`` — when nothing was written, which is either an
    #: explicit opt-out or a directory the harness could not write, and the
    #: second says so in ``reason``.
    GATE_REQUESTED: ("approval_id",),
    #: ``index`` — the step whose model call this is about.  Present on
    #: every report the mission loop's own calls produce, which is every
    #: report this harness emits today; OPTIONAL because the fact is
    #: about a call and a call need not belong to a numbered step.
    #:
    #: ``detail`` — what the **server** said, scrubbed like every other
    #: free-text field on this stream: the body of its 503, the sentence
    #: under a 4xx, the exception behind an ``absent``, or — where
    #: nothing was said by anyone — this harness's own account of what it
    #: observed.  Prose for a person and never a machine channel: branch
    #: on ``state``, show ``detail``.
    #:
    #: ``since_s`` — how long this run had been waiting on the model when
    #: the state was reported, in seconds, measured from the start of the
    #: model call the report belongs to.  On the ``loaded`` that ends a
    #: wait it is therefore how long the wait lasted, and on a ``queued``
    #: it is how late the first byte is.  A number for a person to read
    #: rather than a clock to compute with, on the harness's own
    #: monotonic clock, and unrelated to ``elapsed_s`` on
    #: ``mission_finished``, which counts the whole mission.
    #:
    #: ``retry_after_s`` — the server's own ``Retry-After``, in seconds,
    #: on the states where a server sent one (a 429's, a 503's).  Absent
    #: when it asked for nothing, which is most of the time, and it is
    #: the one field that makes the same state worth emitting twice: a
    #: queue that has gone from ten seconds to sixty is news.
    MODEL_STATE: ("index", "detail", "since_s", "retry_after_s"),
}

#: Fields an event may carry and a consumer must therefore reach for with a
#: default.  Listed rather than left to be discovered, so that "optional" is a
#: statement this repo made and not an accident of which path happened to run.
#:
#: Every event is a key, because :data:`COMMON_OPTIONAL` is true of every
#: event; an event with nothing of its own carries exactly the common half.
#: Built rather than written out, so the day a second common field is added
#: there is one line to change and no tuple to forget.
OPTIONAL: dict[str, tuple[str, ...]] = {
    event: _OWN_OPTIONAL.get(event, ()) + COMMON_OPTIONAL
    for event in EVENTS
}


# ── the words the end of a mission can say ───────────────────────────────────

#: Every value ``outcome`` can carry, on ``mission_finished`` and on ``answer``.
#:
#: ``incomplete`` is the transcript's default and therefore the word a mission
#: ends on when it ended by **raising** — ``mission_finished`` is emitted from a
#: ``finally``, so a crash still closes the stream, and it closes it holding the
#: outcome nothing got round to setting.  A consumer treating ``incomplete`` as
#: "stopped, and the reason is on stderr" is reading it correctly.
#:
#: It is also the word a **cancelled** run ends on — a caller threw the switch,
#: or the process was sent ``SIGTERM`` — and there the reason is not on stderr
#: but on the record, as ``reason: "cancelled"``.  See :data:`OPTIONAL` for why
#: that is a field and not a sixth word here: a consumer's closed set of
#: outcomes is the thing this tuple exists to let it assert, and widening it is
#: a cost paid by every consumer, where an optional field is paid for by the
#: ones that want the detail.
#:
#: ``budget_exhausted`` says the run hit a **hard bound an operator set** — it
#: never means the model gave up, and it never means the harness decided the
#: question had gone on long enough: nothing here bounds a run that nobody
#: bounded.  Which bound is on the record, as ``budget``, and reading the word
#: without it is reading half a sentence: ``steps`` and ``seconds`` are both
#: this word, and only one of them is fixed by asking a smaller question.
#:
#: A run the **supervisor** wound up is not this word.  It ends on whatever
#: the answer it was asked for earned — usually ``answered`` — with
#: ``reason: "stuck"`` beside it, because "it repeated itself" and "it ran
#: past a number you chose" are different facts and a consumer acts on them
#: differently.
OUTCOMES: tuple[str, ...] = (
    "answered",
    "answered_with_caveat",
    "awaiting_approval",
    "budget_exhausted",
    "incomplete",
)


# ── how a consumer spawns us ─────────────────────────────────────────────────

#: The mission-mode flags a consumer may rely on.  Every one of these is
#: accepted by the parser :func:`core.cli._main` builds and there is a test
#: that says so; the rest of the CLI is a person's surface and may move.
#:
#: ``--version`` is the one that starts no mission: it prints the installed
#: distribution's version and exits 0.  Published with the rest because
#: identifying the harness is a deployment's business — a platform that
#: pins a release has to be able to ask the binary on the host which one it
#: got, and until it existed the only answer was to ask ``pip`` about a name
#: and hope the thing on ``PATH`` came from it.  It carries no records and
#: is not part of the stream's vocabulary.
CLI_FLAGS: tuple[str, ...] = (
    "--mission", "--mcp-url", "--mcp-stdio", "--mcp-token",
    "--mcp-timeout",
    "--mission-steps", "--mission-seconds",
    "--provider", "--model",
    "--profile", "--unsandboxed", "--skill", "--swarm", "--events",
    "--history", "--gate-tool", "--approval", "--resume", "--temperature",
    "--top-p", "--seed", "--protocol", "--no-stream", "--control",
    "--gate-wait", "--replay", "--grant",
    "--campaign", "--campaign-plan",
    "--no-grounding", "--defer-skills", "--active-skill",
    "--cognition", "--compiled-context", "--graph-context",
    "--swarm-steering",
    "--no-task-state", "--task-owner", "--task-thread",
    "--task-state-in", "--task-state-out",
    "--capture",
    "--version",
)

#: The environment a consumer may set.  Same standing as :data:`CLI_FLAGS`:
#: read somewhere in ``core/``, and tested to still be.
#:
#: ``MCP_TOKEN`` and ``MCP_CLIENT_NAME`` are the tool plane's credential and
#: the name it is announced under; ``MCP_URL`` and ``MCP_STDIO`` are the
#: environment forms of the two transports; ``ELF_PERSONALITY`` and
#: ``TAI_PERSONALITY`` point at persona files, on **every** entry point and not
#: only ``tai`` — ``TAI_PERSONALITY`` first where both are set;
#: ``LOCAL_API_BASE`` and ``LOCAL_MODEL`` aim the local backend;
#: ``MISSION_SKILL``, ``MISSION_SWARM``, ``MISSION_EVENTS``,
#: ``MISSION_HISTORY`` and ``MISSION_SECONDS`` are the environment forms of
#: ``--skill``, ``--swarm``, ``--events``, ``--history`` and
#: ``--mission-seconds`` — the last being the run's wall-clock budget, unset
#: meaning **unbounded**, because a default nobody chose that killed a slow
#: local model mid-answer would be a regression and not a safety net;
#: ``JUDAIS_LOBI_PROFILE`` is the environment
#: form of ``--profile`` — the capability profile the run is governed by, and
#: since the default is now the deny-by-default ``safe`` profile, the variable
#: a consumer sets when a hosted mission needs more than read-only;
#: ``JUDAIS_LOBI_SANDBOX`` is the environment form of ``--unsandboxed``
#: (``none``) and can also force ``bwrap``, which is a refusal on a host
#: without it rather than a silent downgrade; ``JUDAIS_LOBI_AUDIT`` moves the
#: audit file (a path) or silences it (``none``/``off``), and either way the
#: opening frame's ``audit_ref`` says what happened; ``JUDAIS_LOBI_RUNS`` does
#: the same for the durable transcript — a path moves the run directories,
#: ``none``/``off`` keeps none at all, and either way ``run_id`` on the
#: opening frame is present exactly when there is one to name;
#: ``JUDAIS_LOBI_APPROVALS``
#: moves the directory of durable approval records (a path) or turns them off
#: (``none``/``off``), and off means a gate carries no ``approval_id`` and so
#: produces nothing anybody can decide against; ``MISSION_APPROVAL`` is the
#: environment form of ``--approval``, the id of a decision already made that
#: this run is carrying;
#: ``MISSION_RESUME`` is the environment form of ``--resume``, the run id of
#: a recorded mission to carry on from — the objective comes off that run's
#: own record, so the positional message may be omitted with it;
#: ``MISSION_REPLAY`` is the environment form of ``--replay``, the run id of a
#: recorded mission to run AGAIN from its recording — the model's replies come
#: out of that run's ``model.jsonl`` in order and its tool results out of
#: ``tools.jsonl``, so no server is dialled and no model is asked, and the
#: replayed run is a **new** run directory whose ``meta.json`` carries
#: ``replay_of`` and the ``drift`` between what it asked and what was
#: recorded.  It is not ``MISSION_RESUME``: that continues an unfinished run
#: against a live model, where this re-runs a finished one against a
#: recording, which is how a grounding change is scored on yesterday's runs;
#: ``MISSION_CONTROL`` is the environment form of ``--control`` — where a
#: platform writes NDJSON commands **into** a running mission (``fd:N``, a
#: FIFO, a path, or ``-`` for stdin), which is the only lever into a turn
#: besides ``SIGTERM``; ``MISSION_GATE_WAIT`` is the environment form of
#: ``--gate-wait`` — how many seconds a run standing at a gate waits, in-turn,
#: for a ``gate_decision`` on that channel before ending the turn at
#: ``awaiting_approval`` (``0`` = never wait, the 0.11 behaviour; default 300;
#: an unattended caller sets it low so a gate nobody is watching does not hold
#: the turn open);
#: ``MISSION_PROTOCOL`` is the environment form of ``--protocol`` — ``json``
#: (the default, and the loop as it has always run) or ``native``, which
#: declares the tools as functions and constrains the decoder to them.
#: ``native`` is refused at the door on a backend whose capabilities do not
#: declare both ``supports_tool_calls`` and ``supports_tool_choice_required``,
#: because a mission that silently fell back to prose would be measured as
#: the protocol it was not running.
#: ``MISSION_NO_GROUNDING`` is the environment form of ``--no-grounding``
#: — set to anything non-empty and this run's answers are neither checked
#: nor sent to a critic: no validator is built from the skill's
#: ``grounding:`` block (which is still parsed, so an unusable one still
#: refuses at the door), no repair turn is spent, no caveat is appended,
#: and **no ``grounding`` record appears on the stream at all**.  A
#: consumer reading that absence must not read it as a pass: a run whose
#: answers were never checked and a run whose answers passed are
#: otherwise identical on the wire, which is why ``no_grounding`` is
#: recorded in the run's ``meta.json``.  For a CONVERSATIONAL surface,
#: where the figures in an answer come from the tool catalogue rather
#: than from a tool result; not for one that drafts governed findings.
#: ``MISSION_STREAM`` is the environment form of ``--no-stream``, spelled
#: the way round a consumer wants to read it: ``off``, ``0``, ``false``,
#: ``no`` or ``none`` turn the streamed model call off and anything else —
#: including unset — leaves it **on**, the default, because the deltas are
#: what a pane renders while a minutes-long mission is still thinking.
#: Turning it off costs a consumer nothing but the deltas: the same
#: ``answer`` record arrives at the same moment it always did.  It has no
#: effect on a backend whose capabilities do not declare
#: ``supports_streaming``, which is asked before the flag is consulted.
#:
#: ``JUDAIS_LOBI_COGNITION`` is the environment form of ``--cognition`` —
#: set to anything non-empty and the run carries a shadow cognitive state,
#: fed from its own tool receipts and written as ``reasoning.jsonl`` in the
#: run directory beside ``events.jsonl``.  **It adds nothing to this
#: contract**: no record type, no field, no outcome, and no change to the
#: order or content of anything on the wire.  A consumer has nothing to do
#: about it, which is the point — it is a file a run leaves behind, and a
#: run with it off is byte for byte the run it was before the flag existed.
#: It needs a run directory: with ``JUDAIS_LOBI_RUNS`` off there is nowhere
#: to write the file and the harness says so rather than pretending.
#:
#: ``JUDAIS_LOBI_COMPILED_CONTEXT`` is the environment form of
#: ``--compiled-context`` — set to anything non-empty and each step's model
#: input carries one block of what that state holds, replacing the block the
#: step before it had.  It **implies** ``JUDAIS_LOBI_COGNITION`` and turns it
#: on rather than refusing.  It adds nothing to this contract either: no
#: record type, no field, no outcome, and nothing new on the wire — what
#: changes is the model's *input*, which is visible only in the run's own
#: ``model.jsonl``.  It gates nothing: no answer is held, checked or refused
#: against the block, and a compiler that fails leaves the mission as it was.
#: A consumer that pins a release and compares recorded prompts should know
#: that a run with this on asked different questions than the same run with
#: it off — which is the point of the flag and the reason it is off by
#: default.
#:
#: ``JUDAIS_LOBI_GRAPH_CONTEXT`` is the environment form of
#: ``--graph-context`` — set to anything non-empty and the run keeps its
#: links as a topology in ``graph.jsonl`` beside the reasoning log, and the
#: compiled block gains one RELATED section naming what a bounded walk out
#: from the owed lines reaches.  It **implies**
#: ``JUDAIS_LOBI_COMPILED_CONTEXT``, and through it ``JUDAIS_LOBI_COGNITION``,
#: and turns them on rather than refusing.  It adds nothing to this contract
#: either: no record type, no field, no outcome, nothing new on the wire, and
#: one more file a run leaves behind.  What changes is the model's *input*,
#: one section further than the flag above it, and the same warning applies
#: to a consumer comparing recorded prompts.
#:
#: ``JUDAIS_LOBI_SWARM_STEERING`` is the environment form of
#: ``--swarm-steering`` — set to anything non-empty and a **staged** turn's
#: planner is offered the independent groups of what the run still owes,
#: one bounded block per planning round.  It **implies**
#: ``JUDAIS_LOBI_COGNITION`` for the same reason the one above does.  It
#: adds nothing to this contract either: no record type, no field, no
#: outcome, nothing new on the wire — what changes is one planning prompt,
#: visible only in the run's own ``model.jsonl`` — and it decides nothing:
#: no child is forced per group, no plan is refused for ignoring it,
#: nothing reaches the supervisor, and a turn that is not staged asks the
#: question it would have asked with the variable unset.
#:
#: ``JUDAIS_LOBI_MAX_OUTPUT_TOKENS`` is how many completion tokens the
#: ``--provider local`` backend asks for when a caller names no number.
#: It has **no flag**: it is configuration of the endpoint a deployment
#: points at, like ``LOCAL_API_BASE`` and ``LOCAL_MODEL`` beside it, and
#: it is read by the backend itself.  Unset, blank, unparseable or
#: non-positive all mean the selected output profile — zero is not a value,
#: because a zero-token completion is every answer empty by typo.
#:
#: It is published because the *absence* of a bound was not a neutral
#: state.  A request with no ``max_tokens`` is bounded by the served
#: endpoint's ``max_model_len − prompt_tokens`` instead, and the thing
#: that then ends a runaway completion is whoever times the turn out —
#: a platform's turn budget, a proxy, an operator — none of which can say
#: *the answer was cut short*, because none of them cut it.  With the
#: harness sending its own number, a completion that hits the ceiling
#: arrives as ``usage.finish_reason`` on the record that follows it.  A
#: deployment whose model reasons at length raises this rather than
#: living with a truncation: the bound is meant to be visible and
#: undoable, never a ceiling nobody was consulted on.
#:
#: ``JUDAIS_LOBI_REASONING_EFFORT`` is ``low``, ``medium`` or ``high``, sent by
#: the same backend as ``reasoning_effort``.  It has no flag for the same
#: reason.  Unset or any other word sends nothing.
#:
#: Where a variable has a flag beside it, it is that flag's argparse
#: default, so the flag still wins: a consumer that exports one and passes
#: the other gets the one it passed.
ENV_VARS: tuple[str, ...] = (
    "MCP_TOKEN", "MCP_CLIENT_NAME", "MCP_URL", "MCP_STDIO",
    "MCP_TIMEOUT_S",
    "ELF_PERSONALITY", "TAI_PERSONALITY",
    "LOCAL_API_BASE", "LOCAL_MODEL", "JUDAIS_LOBI_MAX_OUTPUT_TOKENS",
    "JUDAIS_LOBI_OUTPUT_PROFILE", "JUDAIS_LOBI_REASONING_EFFORT",
    "MISSION_SKILL", "MISSION_SWARM", "MISSION_EVENTS", "MISSION_HISTORY",
    "MISSION_APPROVAL",
    "MISSION_SECONDS",
    "MISSION_RESUME",
    "MISSION_REPLAY",
    "MISSION_PROTOCOL",
    "MISSION_STREAM",
    "MISSION_CONTROL",
    "MISSION_GATE_WAIT",
    "MISSION_NO_GROUNDING",
    "JUDAIS_LOBI_PROFILE", "JUDAIS_LOBI_SANDBOX", "JUDAIS_LOBI_AUDIT",
    "JUDAIS_LOBI_RUNS",
    "JUDAIS_LOBI_APPROVALS",
    "JUDAIS_LOBI_MEMORY", "JUDAIS_LOBI_MEMORY_PRINCIPAL",
    "JUDAIS_LOBI_COGNITION", "JUDAIS_LOBI_COMPILED_CONTEXT",
    "JUDAIS_LOBI_GRAPH_CONTEXT",
    "JUDAIS_LOBI_SWARM_STEERING",
)


# ── what "over" means ────────────────────────────────────────────────────────

#: The exit contract, stated here because it used to live only in the reading
#: habits of the program on the other end of the pipe.  Each clause is a fact
#: about this harness that a consumer is entitled to build on.
EXIT_CONTRACT: Mapping[str, str] = MappingProxyType({
    "stdout": (
        "stdout is prose for a person — panels, emoji, the transcript printed "
        "after the fact. It is not a machine channel and a consumer must not "
        "parse it. It changes whenever the console rendering changes, which is "
        "as often as somebody improves it."),
    "events": (
        "The event sink is the only machine channel. `--events -` writes it to "
        "stdout for somebody with jq, `--events fd:N` to an inherited "
        "descriptor, `--events PATH` to a file opened for append. A consumer "
        "spawning us uses fd: or a path, never `-`, so that the console "
        "rendering and the record stream never share bytes."),
    "silence": (
        "A mission that emits ZERO events has failed. `mission_started` is "
        "emitted before the model is asked and before the tool plane is "
        "touched — before the FIRST call, which on `--swarm` is the router's "
        "own and not the first step's — so an empty stream is a harness that "
        "never got that far: a cold model server, a refused token, an "
        "unreachable MCP endpoint. It is never an empty answer, and a "
        "consumer must report it as a failure rather than render a blank "
        "reply. The EXIT STATUS says so too: a run that never reached its "
        "server exits non-zero with the reason on stderr, so a consumer "
        "that reads the status and a consumer that reads the stream reach "
        "the same conclusion."),
    "finished": (
        "`mission_finished` is emitted from a `finally`, so a mission killed "
        "by an exception still closes its own stream. A stream that simply "
        "stops is indistinguishable from an agent that is thinking, and a pane "
        "showing a spinner forever is the state an analyst cannot leave."),
    "sigterm": (
        "SIGTERM asks a run to WIND UP, and it gets to. The first signal "
        "throws the mission's cancellation: the loop stops at its next step, "
        "the transcript is kept, and the run writes its own `mission_finished` "
        "— `outcome: \"incomplete\"` with `reason: \"cancelled\"` — before the "
        "sink is flushed and closed. So a stopped turn closes its stream with "
        "the record that says it is over, rather than with the record before "
        "it. The default disposition is then restored and the signal re-raised, "
        "so the exit status is still the signal's: a consumer that asked a turn "
        "to wind up sees it wound up, not a spurious clean exit. A SECOND "
        "SIGTERM does not wait — it flushes, closes and dies, so a run stuck in "
        "a model call or a subprocess can still be stopped twice."),
    "control": (
        "`--control` is the only channel INTO a run: NDJSON commands, one "
        "per line, on an inherited descriptor (`fd:N`), a FIFO, a path, or "
        "stdin (`-`). The vocabulary is closed — `inject` (a user "
        "instruction, delivered before the next model call and reported "
        "back as `step_started.injected`), `cancel` (identical to the first "
        "SIGTERM: `incomplete` with `reason: \"cancelled\"`), `cancel_step` "
        "(the calls of the current step that have not been dispatched are "
        "skipped and the model is asked again; a tool already running is "
        "never killed), and `gate_decision` (an `approval_id`, `approve`, "
        "and a `decided_by` that must name somebody). A malformed line, an "
        "unknown word or a decision signed by nobody is DROPPED with one "
        "sentence on stderr and the run carries on; a channel nobody writes "
        "to, or one whose writer goes away, is not an error and the mission "
        "ends as it would have with no channel at all. Nothing on this "
        "channel is an event: the run answers it by doing the thing, and "
        "`injected` is the only trace on the stream."),
    "diagnostic": (
        "stderr carries the diagnostic. Its tail is what a consumer shows when "
        "a mission produced no events, or produced events and then stopped "
        "without an answer. It is a traceback, and it is SCRUBBED BEFORE IT IS "
        "WRITTEN: home directories, this host's name, credentials held in this "
        "process's environment and absolute frame paths are replaced with "
        "stable tokens — `<home>`, `<host>`, `<cwd>`, `<site-packages>`, "
        "`<stdlib>`, `<redacted:NAME>` — by `core.redact`, the same redactor "
        "every free-text field on the event stream (`error`, `problem`, "
        "`reason`, `text`, `caveat`, `detail`, `unsupported`) passes through. "
        "So a consumer may show it to somebody who is not an operator. It is "
        "still a traceback: prose for a person, never a machine channel. "
        "`tool_result.output` and `arguments` are deliberately NOT scrubbed — "
        "they are the evidence and the call, and the mission store holds the "
        "same bytes."),
})


# ── the check a consumer runs ────────────────────────────────────────────────

def conforms(record: Dict[str, Any]) -> List[str]:
    """Everything wrong with one record, as sentences.  Empty means fine.

    Pure, stdlib, and no opinion about *where* the record came from: a
    consumer feeds it lines it just parsed out of an NDJSON file, a test feeds
    it the dicts an observer collected, and both get the same answer.

    What it checks is exactly what :data:`FIELDS` and :data:`EVENTS` promise —
    that the record names an event this version declares, that every required
    field for that event is present, and that any ``schema_version`` it
    carries is one this module understands.  It deliberately does **not**
    check types or complain about extra keys: an added optional field is a
    minor change by the rule at the top of this module, and a checker that
    failed on one would make every additive release a breaking one.
    """
    problems: List[str] = []
    if not isinstance(record, dict):
        return [f"not a record: {type(record).__name__}"]

    version = record.get("schema_version")
    if version is not None and version != SCHEMA_VERSION:
        problems.append(
            f"schema_version is {version!r}; this contract is {SCHEMA_VERSION}")

    event = record.get("event")
    if event is None:
        problems.append("no 'event' field")
        return problems
    if event not in FIELDS:
        problems.append(f"unknown event {event!r}")
        return problems

    for name in FIELDS[event]:
        if name not in record:
            problems.append(f"{event}: missing required field {name!r}")
    return problems
