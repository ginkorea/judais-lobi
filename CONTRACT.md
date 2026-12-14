# The mission contract

**Schema version 1.**

This is what a program that runs `judais --mission` may rely on. It is the
human rendering of `core/runtime/contract.py`, which is the authority; a test
(`tests/test_contract.py`) fails if the two disagree, so this file cannot quietly
go stale.

It exists because the halves now move separately. TAIPAN pins a release of this
repo, spawns the CLI, and reads NDJSON off an inherited descriptor. Everything
below used to be convention — names in a docstring, outcome words scattered
through the loop, a `repairing` field the consumer indexed and this repo had
never written down. Convention is fine while one person holds both halves. It
is not fine once they ship on different days.

## Reading the stream

One JSON object per line, flushed as it happens, UTF-8 and not escaped.

```
--events -        stdout, for a person with jq
--events fd:N     an inherited descriptor — what a harness uses
--events PATH     a file, opened for append
```

Switch on `event`. **Drop record types you do not know**: this repo may add one
in a minor release, and a consumer that fails on an unrecognised name would turn
every addition into a breaking change. Assert your ignorance in a test rather
than in production — TAIPAN's `bridge.READS` is a frozenset with a test that
fails when this repo declares something new, which is how "no opinion" stays a
decision somebody made.

## Events

Every field listed is present on **every** emission of that event, from the
direct loop and from `--swarm` alike. Index them without a default.

| event | required fields |
| --- | --- |
| `mission_started` | `schema_version`, `objective`, `catalogue`, `gated`, `max_steps`, `history` |
| `step_started` | `index` |
| `reply_rejected` | `index`, `problem` |
| `tool_call` | `index`, `tool`, `arguments` |
| `tool_result` | `index`, `tool`, `arguments`, `ok`, `exit_code`, `output`, `error`, `handle`, `truncated` |
| `gate_requested` | `index`, `tool`, `arguments`, `reason` |
| `answer_delta` | `index`, `part`, `text` |
| `answer` | `text`, `outcome` |
| `grounding` | `ran`, `grounded`, `verified`, `repairs`, `repairing`, `caveat`, `unsupported`, `silent`, `uncited`, `checks` |
| `mission_finished` | `outcome`, `steps`, `max_steps` |
| `model_state` | `state`, `provider`, `model` |

### Optional fields

Everything below is read **with a default**. A field may be absent because
nothing was configured, because the run had nothing to say, or because the
consumer is older than the field — and adding one is a minor change by the rule
at the bottom of this page, so a stream may always carry a name you have never
heard of. Two events have none of their own: `answer_delta` and `grounding`
carry their required fields and nothing but `branch`, which every event may
carry and which is described below the table.

| event | optional fields | what they add |
| --- | --- | --- |
| **`mission_started`** | `sandbox`, `profile`, `audit_ref`, `run_id`, `protocol`, `granted`, `history_checkpoint` | the run's posture and scopes; `history_checkpoint: 1` means this run attempted the private v1 conversation checkpoint, not that the disk write succeeded; resume verifies its metadata/digest |
| **`step_started`** | `plan`, `compacted`, `resumed`, `injected`, `catalogue`, `review`, `artifacts` | what happened to this step before it was asked: a staged plan drawn, the conversation shortened to fit the window, an earlier stretch continued, an operator instruction put in front of the model, the supervisor's verdict on a repeating pattern, and — only where it changed — the whole set of tool names the model may name from this step on, because a server may register a tool mid-run and a closed set that allows it lets it join; and, on a campaign step, the files it was handed and the files it owes |
| **`reply_rejected`** | `tool`, `usage` | the name the model wrote, when it got as far as one; and what the rejected call cost, because a rejected reply is still a billed reply |
| **`tool_call`** | `usage`, `call` | what the model call that chose this tool cost; and which call of the turn it is when the model asked for several |
| **`tool_result`** | `call`, `quoted_history`, `receipt`, `redacted_receipt` | `call` pairs the result with its tool call; `quoted_history: true` marks a conversation-history read (including a reread), not verified evidence or new authorization. `receipt` optionally references a private v1 checkpoint by status/id/digest/byte count/redaction flag; no payload or filesystem path travels in it. `redacted_receipt: true` preserves redacted-source provenance through local rereads |
| **`gate_requested`** | `approval_id` | the name of the durable record this request was written to, which is what a decision is addressed to afterwards |
| **`answer`** | `usage`, `draft` | what the call that wrote this text cost — the repair turn's, on a repaired answer; and `draft: true` on the one answer a run emits after its outcome is already decided (see below) |
| **`mission_finished`** | `usage`, `telemetry`, `budget`, `reason`, `elapsed_s`, `stopped_with_draft`, `task_state` | the run's ledger and optional observation coverage; which budget ran out and by how much; why it ended when the outcome word does not say; the wall clock; whether the run ended early having handed over an answer it had already written; optional measured current-task coverage (see [current task state](docs/current-task-state.md)) |
| **`model_state`** | `index`, `detail`, `since_s`, `retry_after_s` | the step the wait happened in; what the server said about it; how long the run had been waiting when it was reported; and the `Retry-After` the server asked for |

**`branch` may ride any of them**, and is the one optional field that is not
listed per event: see the section below.

### `draft` and `stopped_with_draft` — an answer a run wrote and did not deliver

A mission can write a complete answer and then not return it. There is one way
in: a grounding repair judges the answer ungrounded and sends the model back
around. There are three ways for the model never to write another — the
supervisor winds the run up and the wind-up turn does not answer, the step
ceiling arrives, or the rest of the run goes on refused tool calls — and all
three used to end with the consumer holding an outcome word over prose it had
already been streamed, delta by delta.

Since **1.1.2** the draft is kept and handed over at those exits:

* the `answer` record carries `draft: true`, and its `outcome` is
  `incomplete` or `budget_exhausted` rather than one of the answered words —
  which is the point. The run *did* stop early, and this field is how a
  consumer tells that answer from the answer of a run that finished;
* `mission_finished` carries `stopped_with_draft: true`, because the two are
  read by different consumers: a pane reads the answer, and whoever asks
  afterwards what a run delivered reads its finish record.

The text is the model's own, **unaltered** — nothing is appended to it, because
a run that abandoned a draft has no verdict to append and a sentence written in
by the harness would be a caveat with no check behind it. Both fields are
absent, never `false`, on every ordinary run. `--no-grounding` makes the one
entrance to this state unreachable, so a run under that flag never carries
them.

`plan` rode `mission_started` until 0.8.x: that record is now emitted before
triage — which is itself a call to the model — so at the time it is written
there is no plan and there may never be one. Moving an optional field is a minor
change; a consumer was reading it with a default or was not reading it as
optional.

`granted` is a list of scope names, sorted, and it is **absent** on every run
nobody widened — which is nearly every run. It exists because `profile` stopped
being the whole answer to *what may this run do* the moment `--grant` could add
a scope beside it: a watcher rendering a run's authority reads both, the profile
being the floor a deployment set and this being what somebody typed on top of
it. A grant widens scopes and nothing else, so `sandbox` and `gated` still mean
exactly what they say.

`artifacts` is `{"in": [...], "out": [...]}` — the files a **campaign** step was
handed and the files it owes — and it is absent on every direct and every
staged turn, which have no handoff to describe. A campaign is a plan of
*missions*: each step is a child run under its own skill and its own effective
scopes, and what travels between two of them is a file rather than a summary,
declared in the plan, copied into the child's working directory before it starts
and collected after. `in` is what actually arrived (a declared input whose
producer never wrote it does not appear, and the step is told so); `out` is what
the plan says this step exports, stated before it has written any of them, so a
consumer can render the contract of the step it is watching and not only its
result. The campaign's own plan rides `plan` on the first step in the same
`[{id, goal, rung}]` shape a staged turn's does, with `rung` naming the step's
task template, and `branch` names the step a record belongs to exactly as it
names a stage.

### Since 1.1.3 — what counts as a decision

The JSON protocol asks the model for one object and it still does. What
changed is what happens when the model answers some other way, because a
served model answers however it likes: TAIPAN starts gpt-oss with
`--enable-auto-tool-choice --tool-call-parser openai`, so a decision can
arrive as a structured `tool_calls` entry with the model's *reasoning* in
`content` — whichever protocol the system turn asked for.

A reply is now read four ways, in order, and only the last of them is a
`reply_rejected`:

1. the envelope, with a code fence and a harmony channel marker
   (`analysis` / `commentary` / `final`) taken off the front, and an
   envelope **embedded in commentary** recovered by a balanced scan;
2. a native `tool_calls` entry, as `{"tool": name, "arguments": …}` —
   read under **both** protocols now, because a decision that arrived on
   the channel the loop was not watching used to be discarded;
3. anything else with text in it, as the **answer**. A model that talks
   in prose has answered;
4. an empty reply, which is the one thing asked again — **once**. A
   second empty reply ends the run rather than spending a third turn.

Measured on TAIPAN's hosted mission pane on 6 September 2026. Asked which
APEX tools it had, the model wrote the six `mcp.apex_*` names in plain
prose — complete and correct — and the loop refused it as *not valid
JSON* three turns running until the supervisor called the run stuck: four
steps, 347,000 tokens, and the analyst was handed no answer at all. On
the next turn the model's `mcp.web_search` call arrived in `tool_calls`
with its reasoning in `content`, and that was discarded the same way.

A consumer sees **fewer** `reply_rejected` records and more answers; no
record changed shape, and nothing that parsed before parses differently.

### `branch` — which child emitted the record, when a child did

A `--swarm` turn is one mission made of several child runs, and since 0.16 two
of those children may be working **at the same time**. `branch` says which one
a record came from: `"direct"` for the route a turn takes when its router says
the question needs no plan, and the plan step's own id — `"s1"`, `"s2"` — for
each stage of a staged turn. It is **absent** on every record of every run
without `--swarm`, and on a `--swarm` turn it is absent on the opening frame:
`mission_started` is the turn's, emitted before the router is asked.

**`direct` is the mission's answer, routed direct.** On the unplanned route the
turn's `answer`, `grounding` and `mission_finished` come from the direct child
and therefore carry `branch: "direct"`. Those records still belong to the
**turn** — that is the whole difference between the direct route and a plan
step, whose own opening and closing are dropped and whose id names one stage of
a larger job. So: a record with no `branch` is the turn's; a record with
`branch: "direct"` is the turn's too, told by the child that answered it; a
record with a plan step's id is one step of it. A consumer that groups by
`branch` and renders each group as a sub-agent must special-case `direct`, or
it will show the whole answer of an unplanned turn as somebody's aside.

**A consumer that ignores it reads one correctly-ordered sequence**, which is
the whole reason this is an optional field and not a schema bump. `index` is
allocated by the turn's one observer under a lock, at the moment a record is
emitted, so two children never take the same number and the numbers arrive in
the order they were allocated; the durable log appends under a lock of its
own. Nothing about a parallel turn is out of order — there is simply more than
one thing happening, and `branch` is how you find out.

A consumer that reads it can demultiplex: collect the records of one plan step,
show two steps progressing side by side, or attribute a tool call to the stage
that made it. Group on the value and nothing else — the ids come from the
planner's own plan, they are meaningful only inside one turn, and a redrawn
plan may reuse one. Absence is not a branch called `""`: it means the turn, and
so does `direct`.

### The posture on the opening frame

`sandbox` is `"bwrap"` or `"none"`: the isolation the mission's tool
subprocesses ran under. `"bwrap"` is write isolation with the network denied
unless a tool declared it and the child environment stripped to a small
allow-list; `"none"` is no isolation, reached only by an explicit opt-out
(`--unsandboxed`, `JUDAIS_LOBI_SANDBOX=none`) or a host without bubblewrap.
It describes the subprocess plane only — an in-process MCP tool dispatches
inside the harness process and touches no sandbox whatever this says — and it
rides both the direct and the staged path.

`protocol` says how the model was asked to decide, and it is present **only
when that is not the default**: `"native"` on a run started with
`--protocol native`, and absent on every other run, which a consumer reads as
`"json"`. The absence is the point — it is what keeps every stream recorded
before this field existed byte-identical — and it is the same rule `reason`
and `budget` follow: a field states a fact only when there is one to state.

Under `json` the model writes one JSON object per reply and this harness
parses it; a reply that does not parse is a `reply_rejected` and costs a
turn. Under `native` the request declares the mission's tools as functions,
declares a synthetic `mission_answer(text)` beside them, and asks for
`tool_choice=required` with `parallel_tool_calls=true` — so an unparseable
reply and a tool name nobody offers are *unrepresentable* rather than caught,
and finishing is a call to `mission_answer`. What changes for a consumer:
**one model turn may produce several `tool_call`/`tool_result` pairs under one
`index`**, told apart by `call`.

### `call` — one model turn, several dispatches

`call` is which call of the step this is, 0-based, in the order the model
emitted them. **Absent on the first call of a turn and absent for every call
of a `json` run**, so a consumer that never heard of it reads the stream it
always read. `index` still numbers the *model turn* and is what
`--mission-steps` counts, in both protocols: two records with the same `index`
and different `call` are two dispatches asked for in one breath, not two
steps. A call the harness refused before dispatching it — a schema violation,
a name nobody offers — still uses up its ordinal, because the number describes
what the model emitted rather than what ran. `usage` rides the **first** record
of a turn only: it is the cost of one model call, and a turn that dispatched
three tools did not pay for it three times.

A gated tool under `native` ends the turn on **that** call: the calls before it
have already run and are on the record, the calls after it are not dispatched,
and `gate_requested.reason` says how many were dropped with it.

### `profile`, `audit_ref` and `run_id` — where the run's records are

`profile` is the capability profile the run is governed by — one of `safe`,
`dev`, `research`, `ops`, `god`. Deny-by-default means `safe` unless
`--profile` (or `JUDAIS_LOBI_PROFILE`) opted up, and a watcher reading the
opening frame can tell a read-only mission from one that can write, execute or
reach the open network. The list grows: `research` was added in Phase 15 as
`dev` plus `http.read`, so that reading the web stops costing the profile that
can also push and install. A new **value** on this OPTIONAL field is a
documentation line and not a schema change — a consumer already reads it with
a default and is expected to treat a name it does not know as a profile it has
not heard of, never as an error. Absent, rather than `null`, when the bus was built from a raw
capability engine that never recorded a profile name.

`audit_ref` is a **string or `null`**: the path of the append-only JSONL file
this run's tool dispatches are being recorded in, or `null` when auditing was
turned off explicitly with `JUDAIS_LOBI_AUDIT=none|off`. The default is
`.judais-lobi/audit/<run-id>.jsonl` under the harness's working directory, one
file per process, and `JUDAIS_LOBI_AUDIT=<path>` moves it. The null matters as
much as the path: a consumer that simply finds no audit file cannot tell a
harness that failed to write one from a harness that was told not to, and only
one of those is a decision somebody made. It is a path on the spawning host,
not a URL, and the same string arrives on every mission that process runs.

`run_id` is the durable transcript of this mission: one directory per run
under `.judais-lobi/runs/<run_id>/`, holding an fsync'd append-only
`events.jsonl` and a `meta.json` replaced atomically. Every record on this
stream is appended to that log *before* it reaches the event sink — the sink
is a client of the log, not a second copy of it — each wrapped in a
`{seq, at, record}` envelope. The envelope is the store's numbering and never
travels on the wire, so the records a consumer reads are byte-identical
whether they came off the pipe or off the disk; `seq` is the cursor a replay
resumes from. A log whose records include `mission_finished` is a run that
closed; a log without one is an orphan, which is how a restart tells a mission
that died from a mission that is still going. **Absent, not `null`**, when
nothing is being recorded — `JUDAIS_LOBI_RUNS=none|off`, or a library caller
that passed no store. It is a run id and not a path: the directory is
`<runs root>/<run_id>`, and the runs root is the harness's own
`.judais-lobi/runs/` unless `JUDAIS_LOBI_RUNS` moved it. No credential is
written there — not the value of `MCP_TOKEN`, and not a transport that might
carry one.

### Resuming a run — `resumed`, the step budget, and what does not replay

`resumed` is `{from_seq, steps_replayed}` and rides the **first**
`step_started` of a stretch that continues an earlier one
(`--mission --resume <run-id>`), and no other record of the run.

**A resumed run does not emit a second `mission_started`.** It is the same
mission: one objective, one catalogue, one `run_id`, one log. A consumer
reading the whole log of a run that was resumed twice would otherwise find
three openings for one mission and render three of them; and a follower
holding a cursor is already past the opening, so the frame would be one it
never receives. `step_started` is the next record such a follower *will*
receive and the first moment at which the resumption is true.

`from_seq` is the envelope `seq` the log had reached when the run was
reopened — where the earlier half ends, so a consumer that joined late can
fetch exactly that half and nothing twice. `steps_replayed` is how many steps
were rebuilt out of it, so the `index` on this record — which continues the
earlier numbering rather than starting again — is not read as a gap. A run
resumed with nothing left of its step budget emits no `step_started` at all
and therefore no `resumed`: it goes straight to `mission_finished` with
`budget_exhausted`.

A resumed run's log may therefore hold **more than one**
`mission_finished`. The earlier ones are where a previous process stopped —
`incomplete`, emitted from its `finally`, or written by the orphan
reconciliation below — and `resumed` on the `step_started` that follows is
what says the run went on. Only two recorded outcomes can be picked back up
(`incomplete` and `awaiting_approval`) plus a log with no `mission_finished`
at all; `answered`, `answered_with_caveat` and `budget_exhausted` are
conclusions and are refused, naming the word the run ended on.

**Orphan reconciliation.** Every mission, on the way in, closes the logs of
runs nobody else will: a run in the same store with no `mission_finished`
whose `meta.json` has not been written for 60 seconds gets one appended,
`incomplete`, with `steps` counted off its `step_started` records and
`max_steps` off its opening frame. A follower's stream therefore ends rather
than stopping mid-sentence. The staleness is a guard and not an optimisation
— a mission merely thinking has no `mission_finished` either, and closing its
log out from under it would send the answer it is about to give to nobody —
and the run the closing process is itself working on is excluded outright.
That the run was reconciled is recorded as `orphaned_at` in its metadata and
not as a field on the stream: it is a fact about the run, not about the
mission, and a consumer that had to learn a word to read this ending would be
learning one about the reconciler.

`max_steps` counts the **whole run** across a resume, recorded steps
included, and `mission_finished.steps` likewise — so the two stay comparable.
Without `--mission-steps` the resumed stretch is held to the total the run was
started with, and a run started with no ceiling (`max_steps: 0`) resumes with
no ceiling; with it, the number is read as that many *further* steps and the
total becomes what was spent plus what was asked for. A resume cannot buy a
fresh ceiling by omission, and it cannot invent one either.

Not everything replays. The typed payload of a tool result
(`structuredContent`) never travelled on this stream, so a replayed result has
its text and not its parsed fields: grounding still sees the text, and
`mission_result(handle=…, path=…)` refuses a field path into a replayed
result. The text of a rejected reply is not carried either — `reply_rejected`
carries the refusal, and the reply is precisely the thing that did not parse.
The harness says which of these applied on the console rather than replaying
in silence.

**A staged (`--swarm`) run resumes as a staged run.** Which loop continues a
recorded mission is a property of the *run* and not of the resuming command
line — the same rule `protocol` and the objective are read under — so a run
whose `meta.json` carries a checkpointed `plan` is picked back up by the
staged runner whether or not `--swarm` is typed, and a run recorded by the
ordinary loop is picked back up by the ordinary loop even when it is. The
router and the planner are **not** asked again: the plan is on the record, and
re-deciding it would put a different mission under this run's id. The steps
whose checkpointed outcome is `ok` or `failed` are not re-run and their
summaries go straight to the synthesizer; a step checkpointed
`awaiting_approval` is run again, because nothing was called and the decision
belonged to a person. The plan and `resumed` both ride the first
`step_started` of the new stretch, and its `index` continues the earlier
numbering. The one staged run that is refused is one whose metadata holds no
plan: the steps it had left are unknown, and the refusal says so.

### `compacted` — the conversation had to be shortened

`compacted` is `{dropped_turns, dropped_messages, freed_chars, tokens_before,
tokens_after, limit_tokens, profile, dropped_results}` and is present only on
the steps where older tool round-trips had to be dropped from the conversation
to keep it inside the model's context window. The persona, the tool catalogue,
the seeded history turns, the objective and the newest round trip are never
dropped. The counts describe that one step, not a running total.

`dropped_results` — a key added after `profile`, so a consumer that predates it
reads the record exactly as before — is how many of `dropped_turns` were TOOL
round trips: one model decision and the output that answered it, whether that
answer arrived as one rendered result or as several `tool` messages. It is
named separately because those are what go **first**. Tool output is the bulk
of a long mission and it is the only part of the conversation that is also
somewhere else — the mission's result store still holds every byte of it under
a handle the model can still read — while a turn somebody actually said is
cheap and is what a follow-up question refers back to. So the eviction order is
stale notice, stranded half round trip, tool round trip oldest-first, and only
then the oldest said turn.

It is on the stream because the alternative is the failure it prevents: an
agent whose earlier evidence quietly left its prompt looks, from outside,
exactly like an agent that had it all along. Nothing is lost to the run —
`tool_result` already carried the whole of every result, the mission's result
store still holds them, and the grounding verdict is computed from that store
rather than from the conversation.

### `usage`, `cost` and `elapsed_s` — what a run spent

The additive request metadata contract, separate from these existing spend
fields, is documented in [request metadata](docs/request-metadata.md). It
includes call/parent identity, phase, sanitized provider metadata, independent
stop codes, numeric subset provenance and explicit observation coverage.

`usage` is **what the provider said a model call cost**, and it appears in
two forms.

On `tool_call`, `answer` and `reply_rejected` — the three records that follow
a call to the model — it is *that one call*:
`{prompt_tokens, completion_tokens, total_tokens}`, plus verbatim whatever else
that provider's own `usage` object carried (`prompt_tokens_details` with its
cached-token breakdown, say). On `answer` after a grounding repair it is the
repair turn's call, not the draft's: the per-call field is always the cost of
the call that produced the record it rides on.

**`prompt_tokens` there is one call's, and it is the number to read when a turn
is slow or a base prompt is suspected of having moved.** Dividing the
`mission_finished` total by `calls` to recover a per-call figure is reading the
wrong record: the per-call number is already on the three records above and is
exact where the division is an average. The two do not reconcile, either — the
calls that produce none of those records (a supervisor's review, a staged
turn's router and synthesizer) are counted in the total and appear nowhere
else, and that difference is what the average silently absorbs.

`finish_reason` joins the three counts **only when the completion was cut short
by a token ceiling**, carrying the provider's own word for it (`length` from an
OpenAI-compatible server, `max_tokens` from the Anthropic Messages API). It is
the one key inside `usage` that does not come from the provider's `usage`
object, and it is there because *2,306 completion tokens* and *2,306 completion
tokens and then the ceiling* are different facts about the same call: a
consumer that reads only the count has been told a truncated answer was a
complete one. **Absent on every call that ended on its own terms**, which is
nearly all of them. Render it as a warning beside the answer — it is never a
failure, and the run's `outcome` does not change because of it. (A provider
that puts a `finish_reason` inside its own `usage` object has it carried
verbatim like every other extra it sent; where both exist, the harness's word —
read off the choice this call produced — is the one you get.)

On `mission_finished` it is the **run's ledger**:
`{prompt_tokens, completion_tokens, total_tokens, calls}`, where `calls` counts
the model calls that *reported* usage rather than the calls that were made. On
`--swarm` that is one number for the whole turn — the router, the planner,
every gate, the synthesizer and every sub-mission's own steps — and not the
last sub-mission's.

**It is absent, never zero, when the provider reported nothing.** Local
endpoints frequently report nothing, and three zeros would be a claim about a
call rather than the absence of one. Read it with a default and do not treat a
missing field as free. Nothing in it is estimated: the harness's other token
number is a characters-over-four estimate used to keep a prompt inside a
context window, and it deliberately never reaches this stream.

`cost` — `{amount, currency}` — appears inside the `mission_finished` form only
when the deployment configured a price for the provider and model that ran, in
a `pricing:` block of `.judais-lobi.yml`:

```yaml
pricing:
  openai:
    gpt-4o-mini: {prompt_per_1k: 0.15, completion_per_1k: 0.6}
    "*":         {prompt_per_1k: 1.0,  completion_per_1k: 2.0, currency: USD}
```

This repo ships no price list and must not: prices move, they differ per
account, and a framework that quoted one would be quoting a figure it cannot
know. Absent is the normal case, and a `local` endpoint has no cost unless
somebody priced it.

A **field and not an event**, which was a decision rather than an oversight. A
ledger is exactly the kind of thing that wants a record type of its own, and a
new record type is the one additive change a consumer cannot absorb quietly:
TAIPAN's `bridge.READS` is asserted *equal* to `contract.EVENTS`, so a new
event is a lockstep release on both sides for a number that fits in frames that
already exist. An optional field is read with a default by a consumer that
wants it and ignored by one that does not — the same route `compacted` and
`plan` took.

`elapsed_s` is wall-clock seconds from the mission's first record to its
`mission_finished`, on the harness's own clock — the one `--mission-seconds`
runs against. It is on every `mission_finished` this harness emits, direct and
staged alike, and it is deliberately **not** inside `usage`: `usage` is absent
when the provider reported nothing, and elapsed time is known regardless. Print
it beside `usage.total_tokens`; read both with a default.

### Six records that carry more than their names suggest

- **`tool_call` is emitted before the call is made.** That is what lets a
  watcher show what is about to happen rather than only what happened.
- **`tool_result.output` is the whole result**, not the bounded rendering the
  model was shown. The bound exists because a *model's* context is finite.
- **`gate_requested` is terminal**, and `arguments` travels verbatim. The
  mission stops holding the exact call it proposed, because what a person
  approves has to be the bytes that would run. It carries `approval_id`
  whenever the deployment keeps durable approval records, which it does
  unless `JUDAIS_LOBI_APPROVALS` says otherwise.
  **Terminal unless somebody answers it in time.** With a control channel open
  (`--control`), the run waits at the gate for a `gate_decision` naming that
  `approval_id`, so a consumer may now see a `gate_requested` **followed, under
  the same `index`, by the `tool_call`/`tool_result` for the call it asked
  about** — that is an approval that arrived in-turn, recorded in the approval
  store as `spent` by the person who sent it. A refusal is a `gate_requested`
  followed by nothing and then the next `step_started`: the model was told and
  is trying something else. Nothing times out into a yes; the wait running out
  ends the mission at `awaiting_approval` exactly as it always did, with the
  record left `pending` for `--approval` on a later turn. A consumer without a
  control channel sees no change at all.
- **`grounding` is emitted twice when a repair happens**, on `--swarm` as on
  the direct path. The interim record has `repairing: true` and is work in
  progress — show it, do not latch it. The record with `repairing: false` is
  the verdict. `grounded` says nothing unsupported was found; `verified` says
  something was found to check at all, and a consumer reading only the first
  cannot tell a well-cited answer from one that cited nothing.
  **Each row of `checks` is
  `{check, configured, grounded, verdict, considered, minimum, unsupported,
  detail, advisory}`.** `advisory: true` marks a **second opinion** — today
  only the `critic` row — and such a row is **excluded** from the record's own
  `grounded`, `verified`, `unsupported`, `silent` and `uncited`, all of which
  are computed from the mechanical rows alone. Every mechanical row states
  `advisory: false` rather than omitting it, so a consumer never has to infer
  it from a check's name. **Recomputing a verdict from the rows is not
  promised** — `all(row["grounded"] for row in checks)` would fold a model's
  opinion into a mechanical fact — so read the record's own `grounded`.
  `grounding.unsupported` means *things a check could not support*, which is
  not the same as *absent from every tool output*: for a `reading`, `planes`,
  `attribution` or `subject` row the value is right there in the evidence, or
  is not a value at all, and the row's `detail` says what was wrong with it —
  the figure was read for a field it is not, the answer claimed a tool plane
  nothing on it was dispatched from this run, a figure was attributed to a
  field that does not hold it, or the answer's subject was this run's own
  tooling and no tool was called in it. **The set of check names grows in a
  minor release** — it is content, like the grammars the rows come from, and
  a row is a row whatever it is called. Render an unfamiliar one from its own
  `check`, `verdict` and `detail`; never enumerate the names, and never read
  a name you do not recognise as an error.
- **`step_started` carries the plan on a staged mission**, on the first step of
  each plan drawn. It is the first thing a watcher hears after the planner has
  finished, because the record that opens the stream is written before the
  planner is asked.
- **`mission_finished` says which budget ran out.** `budget` —
  `{which, limit, spent}` — is present **exactly when** `outcome` is
  `budget_exhausted`, and absent on every other outcome, so a consumer may
  branch on the outcome and index the field. `which` is one of `steps`,
  `seconds`, `bytes`, `tokens`; `spent` is not always equal to `limit`, because
  a wall clock is noticed a little after it runs out and reporting the limit as
  the spend would hide by how much. `bytes` and `tokens` are declared and not
  yet emitted by anything: the vocabulary is closed now so that the day
  something spends them, it fills in a field you were already told to expect.
  `reason` is present when the outcome word does not say why, and there are
  two values: `"cancelled"` beside `incomplete`, and `"stuck"` beside
  whatever answer a wound-up run managed to write — see the supervisor
  below.

### `review` — the supervisor, which is what replaced the step budget

**This harness imposes no step budget.** `--mission-steps` is an operator's
optional ceiling, exactly as `--mission-seconds` is, and `max_steps: 0` on
`mission_started` and `mission_finished` says there is no ceiling — which is
the default. A run ends when it answers, when somebody cancels it, when a
ceiling you set is reached (`budget_exhausted`, naming which), or when the
supervisor judges it stuck.

The supervisor watches for **repetition**, never for quantity: the same tool
called with the same arguments returning the same result three times within
the last six calls, three rejected replies in a row, four steps with no new
tool call and no result the run had not already seen, or an oscillation
between two calls (A B A B). A model that spends nine minutes on one honest
turn trips none of them.

A run with `--cognition` on adds one more, `frozen_frontier`: five steps in
which the proof frontier did not move, no contradiction was reduced and almost
nothing new was established. It is the one signal that is not about what the
run *did*, it never fires where nothing is owed, and it changes nothing here —
the same `review` field, the same four verdicts, no new record and no new
field. It is also the one signal that **cannot end a run**: its review is never
offered `stuck`, so `mission_finished.reason` is never `"stuck"` because of it. A consumer that has never heard of it reads it as it reads any signal
name: `signal` is not a closed set, which this document already says.

When one fires, the same model is asked in one plain call what the pattern
means, and the step that follows carries `review`:
`{signal, verdict, reviews_left}` plus `note` when the verdict has one.

- **progressing** — a false alarm. Nothing happens; the field is here because
  "something looked wrong and was judged fine" is a fact worth rendering, and
  an absence cannot state it. That signal's threshold is raised for the rest
  of the run.
- **nudge** — the note was put in front of the model as a user turn, so the
  same record also carries `injected`. `injected` therefore means *a turn
  somebody outside the conversation put into it*, which is an operator on
  `--control` or the supervisor; `review` on the same record is which.
- **stuck** — this step is the run's last. The model is asked for its best
  answer with what it has, so the transcript usually still ends with an
  `answer`, and `mission_finished` carries `reason: "stuck"` beside whatever
  outcome that answer earned. **`stuck` is not `budget_exhausted`** and it is
  not an outcome word: what the run produced and why it stopped producing are
  two facts.
- **replan** — staged turns only, from the review of a failed gate: the plan is
  redrawn around what already succeeded, so the same record also carries
  `plan`.

`reviews_left` is how many reviews the run has after this one. There are at
most three, and **the last one is not offered `progressing`** — a run that
keeps tripping signals and keeps being told it is fine is the endless loop
this exists to catch. After the last review, a signal winds the run up with
no further call.

A staged turn's step-level review happens between sub-missions and rides the
next `step_started` to come through, which is what the field means on the
direct path too. A review with no step after it — the last step of a plan,
settled `stuck` — is not announced; `mission_finished` is what says how the
turn ended.

### `approval_id` — the other half of a gate

`approval_id` names the durable record this request was written to:
`.judais-lobi/approvals/<id>.json` under the harness's working directory by
default, moved or silenced by `JUDAIS_LOBI_APPROVALS`. A gate is answered from
**outside** the run that asked — a different process, sometimes a different
day, always after this one has exited — so the request needs a name that
outlives the process, and this is it. Show it beside the proposed call; carry
it back on the turn that resumes, as `--approval <id>`.

The decision is not made on this stream and is not made by this harness.
Nothing times out into a yes; the record is answered once, by somebody who is
named on it, through the library (`core.runtime.approvals.ApprovalStore.decide`)
or the operator command `judais --mission --approve <id> --decided-by <who>`.
An approved, unspent record then widens exactly one run's gated set by exactly
one tool, and it is spent at the moment that tool is dispatched. **A consumer
sees the widening as that tool's absence from `mission_started.gated`** — there
is no second field announcing it, because the gated list already is the
statement of what this run will not call.

`approval_id` is absent, not `null`, when nothing was written: either an
explicit opt-out, or a directory the harness could not write — and the second
says so in `reason`, because a request with no record is one nobody can ever
answer.

`grounding` is absent altogether when no grounding grammar was configured. An
absent report and a clean one are different facts.

### `answer_delta` — the answer while it is still being written

`answer_delta` carries a fragment of the answer as the model writes it:
`index` is the step whose model call is producing it, `part` is a 0-based
ordinal within that call's answer, and `text` is the fragment. Concatenating
`text` over `part` in order gives the answer **as streamed**.

**It is provisional, and it is replaced rather than completed.** The `answer`
record that follows is the authority and is **always emitted** — never
suppressed because the deltas happened to add up to the same string — so a
consumer renders the fragments as they arrive and then replaces the lot with
`answer.text`. That is not belt and braces: the fragments are decoded out of a
half-written reply, the answer is read out of the finished one, and only the
second has been through the grounding path that may append a caveat to it.

**Zero of them is normal.** A backend that does not declare
`supports_streaming`, a run started with `--no-stream` or `MISSION_STREAM=off`,
a turn that called a tool instead of answering, a library caller whose
`chat_fn` returns a string — all of them produce an `answer` with no deltas
before it, which is exactly the stream every consumer read before this event
existed. A tenth event type is additive and does **not** bump
`SCHEMA_VERSION`; a consumer that has never heard of it drops the records and
renders what it always rendered.

**`part` restarts at 0 for every model call.** A step is one call, so in
practice it restarts every step; a grounding repair turn is a further step
with its own `index` and streams again from part 0. The last `answer` wins.
Key provisional text by `index` and clear it on the next `step_started`: a
turn whose reply was rejected, and a `native` turn whose `mission_answer` was
ignored because it came alongside tool calls, leave fragments behind that no
`answer` will ever replace.

**Each fragment is scrubbed on its own.** `text` goes through the same
redactor as every other free-text field, but it goes through it *per
fragment*, and a credential split across two deltas is not recognisable in
either half. So the fragments are for display: what a consumer keeps, logs or
forwards is the `answer` record.

Fragments are bounded before they are emitted — 64 characters, or a newline,
whichever comes first — because a record per token is a record every 17 ms on
a local endpoint and the durable log pays for each one. A fragment boundary
therefore means nothing: it is not a token, a word or a sentence, and
concatenation is the only operation defined on them.

A staged (`--swarm`) turn emits none of these for its sub-missions, exactly as
it emits none of their `answer` records: a sub-mission's answer is not the
mission's. The synthesized answer arrives whole, as one `answer`.

### `model_state` — why you are waiting

`model_state` says what the thing on the other end of the socket is doing:
`state` is one word, `provider` and `model` are the two names for what was
being asked. It is the eleventh record type and the second one added since
schema version 1 was declared — additive, and it does **not** bump
`SCHEMA_VERSION`. A consumer that has never heard of it drops the records and
renders exactly the stream it always rendered.

**A healthy call emits nothing.** This is not a narration of every model call.
The steady pair — the request went out, the reply came back — is already on the
stream as `step_started` and then `tool_call` or `answer`, so a run against a
model that answers produces not one of these and every stream recorded before
this event existed is byte-identical to the stream it would produce today. What
you receive is the six words that mean *a person is waiting and does not know
why*, and then the `loaded` that ends the wait:

| the harness observed | `state` |
| --- | --- |
| nothing answered on the socket — a refused, reset or unresolved connect, on `GET /models` or on the completion itself | `absent` |
| the endpoint answered and does not list the model this run asks for (or lists none) | `cold` |
| the server answered **503** | `loading` — with its body in `detail` and its `Retry-After` in `retry_after_s` |
| the server answered **429** | `queued` |
| the request was accepted and nothing came back for 20s, and `GET /models` lists the model | `queued` |
| the request was accepted and nothing came back for 20s, and `GET /models` does not list it, or does not answer | `cold` / `absent` — the row above it, asked again |
| the first token arrived and the model is **still answering** 60s after the request went out | `streaming` — with the frames and characters watched so far in `detail` |
| any other 4xx or 5xx, or a read timeout | `failed` |
| a reply, or a first token, arrived — after any of the above | `loaded`, carrying the model id **the server** reported |

`queued` and `loading` are separated **by construction and not by guess**,
because two weeks of watching a local endpoint proved they are the two facts an
operator most needs told apart. `loading` is only ever the server's own answer;
`queued` is only ever said after the harness asked `GET /models` and was told
the model is there. A silence over nothing loaded is `cold`, and a silence over
nothing listening is `absent`. The 20s is
`core.runtime.backends.state.FIRST_BYTE_QUEUED_S` and a constructor argument on
the backend: a local endpoint at 59 tok/s is healthy while it spends tens of
seconds on one answer, so the threshold is a judgement about a person's
patience rather than about a model's speed.

`streaming` is the one word in the table that is **not** a fault, and the
newest. It says the model answered and is still answering: the frames went
past, this harness counted them, and it is telling you rather than leaving you
with a gap. It exists because the first-byte instrument stands down the instant
a token arrives, so a call that trickles for two hundred seconds used to
produce no record at all — a `step_started`, and then nothing, which is the
shape every stall in
`evidence/diagnosis-v1.4.0-regression-2026-09-14.md` has and the reason that
investigation took six passes. The 60s is
`core.runtime.backends.state.STREAMING_LONG_S`, a constructor argument like the
20s beside it, and it is a shade over three times the p90 of the calls measured
there: high enough that a long-but-healthy turn stays quiet, low enough that a
176s call is announced with two minutes still to run. **Said once per call** —
this is a state channel and not a metronome — and **always closed**: by the
`loaded` that follows when the frames stop, whose `detail` says how much
arrived in the end, or by a `failed` when the stream dies mid-answer, is
abandoned, or is cancelled. A wait the harness opens is a wait it closes; you
will not be left holding one.

A first token that is itself slow does not lose the word. The threshold is
re-asked every 60s until a frame has arrived, so a call that spends 90s silent
and then 200s trickling says `queued` at 20s, `loaded` when the token lands,
and `streaming` at the next window — rather than going quiet for the whole
answer because the one instrument fired before there was anything to report.

The eighth word, `asking`, is reported inside the harness and **never reaches
this stream**: it is the steady state, and the record exists to explain a wait.
`contract.MODEL_STATES` declares all eight anyway, because a closed set a
consumer asserts should be the set the harness has rather than the subset
today's emitter uses. **Adding a word to it is additive** and does not bump
`SCHEMA_VERSION`: a consumer meets an unknown `state` exactly where it already
meets an unknown record type, and the answer there is to drop it. A consumer
holding `MODEL_STATES` against its own list will see the list grow, which is
that assertion working rather than a break.

**It is a transition, de-duplicated.** The same word twice running is one
record — three refused connects inside one retry budget say `absent` once —
unless `retry_after_s` changed, which is new information about the same state.
Hold the last one you saw as the current state of the model; clear it on the
`loaded` that follows. `loaded` is emitted **only** after one of the other six:
on a run where nothing went wrong there is nothing to say it about.

`streaming` is the exception to that de-duplication, and the exception matters
on a `--swarm` turn. The other six words are facts about the **endpoint**,
which a run and its children share, so one dead socket reported by three
children is one record. `streaming` is a fact about **one call**: it is
de-duplicated per `index` instead, and the word that ends it — `loaded` when
the stream finishes, `failed` when it dies mid-answer — closes that step's wait
and no other. Two children streaming at once therefore produce two `streaming`
records with different `index`, and two closes. Key your "what is the model
doing" state by `index` and both render; key it by run and you see the later of
the two.

`since_s` is how long the run had been waiting on the model when the state was
reported, from the start of that model call — so on `loaded` it is how long the
wait lasted, and on `queued` it is how late the first byte is. `detail` is what
the server said, scrubbed like every other free-text field here: prose for a
person, never a machine channel. Branch on `state`; show `detail`.

## Outcomes

Carried by `mission_finished`, and by `answer` when there is one.

- `answered` — an answer, and nothing unsupported in it.
- `answered_with_caveat` — an answer that says in its own text what it could not
  support. The caveat is already appended to `answer.text`.
- `awaiting_approval` — the mission reached a gated tool. Nothing was called and
  nothing further happens until a person decides.
- `budget_exhausted` — the run hit a hard bound. Never "the model gave up".
  **Which** bound is on the record, as `budget` — `{which, limit, spent}`, with
  `which` one of `steps`, `seconds`, `bytes`, `tokens` — and reading the word
  without it is reading half a sentence: a mission out of `steps` needs a
  narrower question, a mission out of `seconds` needs a faster endpoint, and
  the word alone does not say which you have.
- `incomplete` — the transcript's default, and therefore the word a mission ends
  on when it ended by raising. `mission_finished` comes out of a `finally`, so a
  crash still closes the stream; the reason is on stderr.

  It is also the word a **cancelled** run ends on — a caller threw the switch,
  or the process was sent `SIGTERM` — and there the reason is on the record
  rather than on stderr, as `reason: "cancelled"`. Cancellation is a field and
  not a sixth word here on purpose: this list is the closed set a consumer
  asserts it knows, widening it is a cost every consumer pays, and a cancelled
  run really is a run that stopped without an answer. A consumer that ignores
  `reason` renders it exactly as it rendered one before the field existed.

## Command line

The mission-mode flags, in `contract.CLI_FLAGS` order. The rest of the CLI is a
person's surface and may move.

- `--mission` — run as a mission rather than a chat turn.
- `--mcp-url` — a tool plane, over streamable HTTP. **Repeatable**, and it may be given beside `--mcp-stdio`: a deployment composes its own governed plane with somebody else's.
- `--mcp-stdio` — the other transport: a tool plane to spawn on this host, as a command line. **Repeatable**, and combinable with `--mcp-url`.
- Every server gets a **namespace** and its tools are registered as `<namespace>.<tool>`. The first server is `mcp` — unchanged, so a single-server deployment reads exactly the names it always read — the next `mcp2`, then `mcp3`; or write it on the flag as `--mcp-stdio 'name=<command>'` / `--mcp-url 'name=<url>'`, where *name* is `[A-Za-z_][A-Za-z0-9_-]*`. Order is stdio servers first, then HTTP, each in the order given. Two servers may not share a namespace. (A stdio command line that begins with an environment assignment reads its first word as a namespace; write `env FOO=bar …`.)
- `--mcp-token` — bearer token for `--mcp-url`. **Repeatable**, and paired with the `--mcp-url` in the **same position** — a token is one server's credential and is never reused for another. Give one per URL, `''` where a URL needs none; a count that does not match is refused. A token with no URL at all is ignored. Prefer `MCP_TOKEN`: an argument is visible in `ps`.
- `--mcp-timeout` — per-call timeout for MCP tool calls, in seconds, for every server on the plane. A property of the platform holding the other end, like `--gate-wait`: a broker that stages a large bundle before returning its handle legitimately takes longer than the default 30. Non-positive means the default; the call that overruns it fails as a tool error on that call, not as the end of the run.
- `--mission-steps` — the budget in **model turns**; arrives back as `max_steps`. Default 8. Under `--resume` it is read as that many *further* steps, and unset the resumed run is held to the total it started with.
- `--mission-seconds` — the wall-clock budget for the whole run. Unset is
  **unbounded**. Checked between steps and before each model call, and shared by
  every stage of a `--swarm` turn; a call already in flight is not interrupted,
  so the real bound is this plus one round trip. Running out arrives back as
  `budget_exhausted` with `budget.which == "seconds"`.
- `--provider` — which backend.
- `--model` — which model on it.
- `--profile` — the capability profile: deny-by-default `safe`, then `dev`, `research`, `ops`, `god`. Arrives back as `profile`.
- `--unsandboxed` — run tool subprocesses with no isolation. Without it, `bwrap` wherever bubblewrap exists. Arrives back as `sandbox`.
- `--skill` — the skill manifest: tool subset, prompt, grounding grammar. **Repeatable**: several manifests compose into one mission. The FIRST is the primary and owns what a mission has one of — the name every record is filed under, the version, and the answer shape (a supporting skill's `output_format` is dropped); the rest add tools (union, first-seen order, required beats optional), prompt text in listed order, and grounding strictness (unioned, never intersected). Two skills that disagree about a scalar — the identifier grammar, the number grammar, `max_repairs` — or about what a plane name means, or that name two SDKs, are refused at the door listing every disagreement at once. The environment form takes an `os.pathsep`-separated list; one value behaves exactly as one `--skill` always has.
- `--active-skill` — restore a configured skill ID selected in this conversation. Repeatable; requires `--defer-skills`. Restores instructions and tool selection, not permissions or approvals. Resume must retain the recorded selection.
- `--swarm` — triage first, then stage the mission if it needs staging.
- `--events` — where the NDJSON goes **out**. See above.
- `--history` — prior turns, seeded as chat messages ahead of the objective.
- `--no-task-state` — opt out of default run-local task/reference tracking. Cannot be combined with scoped task flags; resume/replay retain their recorded enabled/disabled mode.
- `--task-owner` — caller-supplied owner binding for private handoff, paired with `--task-thread`. This is not authentication; the application supplies the authenticated identity, never conversation text.
- `--task-thread` — caller-supplied private thread binding, paired with `--task-owner`.
- `--task-state-in` — path to a private, bounded prior-turn handoff pointer. Requires both scope flags and resolves source snapshots through the same host's `JUDAIS_LOBI_RUNS` store, not an arbitrary payload or peer message.
- `--task-state-out` — path for this turn's private scoped handoff pointer, exported at finalization. Requires both scope flags; use distinct per-turn paths and private caller-controlled ordering. See [current task state](docs/current-task-state.md).
- `--gate-tool` — offer a tool and refuse to call it. Repeatable. Names resolve through the same `same_tool` rule a manifest's `allowed_tools` uses, so a bare name matches the namespaced one the bus dispatches; a name matching nothing, or matching two offered tools, is a refusal at the door listing what was offered.
- `--approval` — an approval id somebody has already decided. Lifts that one tool out of the gated set, for this run only, and is spent when the tool is dispatched. A pending, refused, spent or abandoned record is refused at the door, naming the state.
- `--resume` — carry on a recorded mission by its `run_id`. The objective comes off that run, so the positional message may be omitted; a different one is refused. A finished run is refused, except one that ended `awaiting_approval`.
- `--temperature` — sampling, when it must be stated rather than the server's.
- `--top-p` — likewise.
- `--seed` — likewise, for a run somebody intends to reproduce.
- `--protocol` — `json` (the default) or `native`. Arrives back as `protocol` on `mission_started`, and only when it is `native`. Refused at the door on a backend that does not declare `supports_tool_calls` and `supports_tool_choice_required`, because a run that asked for the constrained decoder and silently got prose would be measured as the protocol it was not running. On `--resume` it comes off the recorded run; stating one that disagrees with the record is refused, naming both.
- `--no-stream` — ask the model for the whole reply at once. Streaming is **on** by default wherever the backend declares `supports_streaming`, and the only difference it makes to this stream is the `answer_delta` records: the same `answer` arrives at the same moment either way.
- `--control` — where NDJSON commands come **in** from: `fd:N`, a FIFO, a path, or `-` for stdin. Four words — `inject`, `cancel`, `cancel_step`, `gate_decision` — and a bad line is dropped, never fatal. See the exit contract.
- `--capture` — where the host records this mission: `fd:N`, one end of a Unix stream socket the host holds. Every model request and reply and every tool call is sent over it as it happens. The mission never waits for it: a channel that is missing, slow or closed costs the recording only, and one `[capture] {…}` line on stderr says how many records were kept and why any were not. No event on the stream changes. See [recording a mission](docs/session-capture.md).
- `--gate-wait` — seconds a run standing at a gate waits in-turn for a `gate_decision` on `--control` before ending the turn at `awaiting_approval` (the decision then arrives on a later turn via `--approval`). Also capped by `--mission-seconds`. `0` = never wait; default 300. An unattended caller — an eval driver, a batch, a pane nobody is watching — sets it low.
- `--defer-skills` — direct missions only: expose an index of configured skills and their tool names first. The mission calls the internal `select_skills` tool with one or several configured IDs to load their full instructions and schemas, and may replace that selection later. Hidden tools cannot execute; newly selected tools wait for the next model turn. The complete configured manifests still set the unchanged permissions and sandbox ceiling; evidence checks accumulate across selected skills and direct resumes. Resume must retain the recorded loading mode. Swarm, campaign and recorded-replay combinations are not yet supported and refuse before execution. `--no-grounding`, when explicitly selected by the operator, still disables those checks.
- `--no-grounding` — do not check this run's answers and do not ask a critic about them. The skill's `grounding:` block is still **parsed**, so an unusable one is still a refusal at the door; nothing is built from it. No validator, no critic, no repair turn, no caveat, and **no `grounding` record on the stream at all** — which a consumer must not read as a pass: a run whose answers were never checked and a run whose answers passed are otherwise identical on the wire, and `no_grounding` is recorded in the run's `meta.json` for exactly that reason. For a CONVERSATIONAL surface, where the figures in an answer come from the tool catalogue rather than from a tool result and a repair turn rewrites a correct answer into a compliance report; not for one whose answers are governed findings.
- `--cognition` — carry a **shadow** cognitive state through the run: every tool receipt is harvested into propositions whose evidence is the receipt, and the kernel's whole event log is written as `reasoning.jsonl` in the run directory beside `events.jsonl`, `model.jsonl` and `tools.jsonl`, under the same `JUDAIS_LOBI_RUNS`. It adds **nothing to this contract**: no record type, no field, no outcome word, no new outcome, and no gate on an answer. With it off a run is byte for byte the run it was before the flag existed. With it on and **no goals loaded** — which is every run until a rule pack gives it some — the only difference in what is recorded is that file. With it on and goals loaded, the supervisor gains one more signal, `frozen_frontier` (see `review` above): a run whose proof frontier stops moving may spend one advisory review turn it would not otherwise have spent, which rides the `review` field that already exists, carries no new verdict, and cannot end a run at all — the review is never offered `stuck`, and where the review budget is spent it produces no review rather than a wind-up. It is not free of **time**: the harvest and one `fsync` run inside the step, on the loop's own thread, at roughly 6 ms a step on the machine this was measured on — noise beside a model call, a real number beside a tight `--mission-seconds`. "Shadow" is a claim about gating, not about the clock: nothing here is ever waited on for permission, and no answer is held, changed or refused because of it. It needs a run directory — with the store off there is nowhere to write it and the harness says so. `reasoning.jsonl` carries three version numbers of its own — the file's shape, the kernel's event vocabulary and the kernel engine that assigned the ids — and none of them is `schema_version`.
- `--compiled-context` — put the runtime's **view of the problem** into each step's model input: one block, replacing the block the step before it had, holding the established facts as `entity · field = value` lines with the receipt handle each came from, both sides of every open conflict — including, where the skill's pack declares `constraints:`, a `constraint:` line naming a declared arithmetic that does not hold over the facts, which is recorded and advisory like everything else in the block — and what is only a model's claim — each graded `verified` / `sourced` / `model-extracted` / `speculative`, marked `disputed` where something contradicts it, and marked `derived` where the runtime *concluded* the line rather than read it — a derived line's receipts are its premises', so the handle it prints is not one a model may cite as a source. Where the run has goals loaded it also carries **OWED**: the proof frontier, one line per unresolved obligation — the pattern that is missing, the goal it serves, and whether it is open or blocked and on how many — ranked cheapest-first, and saying so when the frontier walk itself stopped short. Those lines are **state, not instruction**: they say what is missing and never what to call. It **implies `--cognition`** and turns it on rather than refusing, because the view is compiled from that state; it therefore needs the same run directory. It adds **nothing to this contract**: no record type, no field, no outcome word, nothing new on the wire. What changes is the model's *input*, which is visible only in the run's own `model.jsonl` — a consumer comparing recorded prompts across a pin should expect a run with this on to have asked different questions than the same run with it off, which is the point of the flag and the reason it is off by default. It **gates nothing**: no answer is held, checked or refused against the block, and a compiler that fails stops compiling, writes one note into `reasoning.jsonl` and leaves the mission exactly as it was. The block rides **last**, next to the current turn, so the cached prefix (persona, protocol, catalogue, conduct) does not move for it; it is bounded to 4,000 characters, and what does not fit is named in the block rather than dropped in silence, pointing at the mission's **result store** — the block is itself window pressure, so a promise that the receipts are still in the transcript is one the block can falsify, while the store holds every receipt whole under the same handle the fact lines print.
- `--swarm-steering` — offer a **staged** turn's planner the **independent groups** of what this run still owes: the proof frontier partitioned by what the store's own links say is the same subject, so two obligations that share no subject fall in different groups and two that a link joins fall in one. One bounded block per planning round — capped at 4 groups and 3 owed lines each, with both overflows named, and saying so when the frontier walk was itself cut short, because an obligation the walk never reached could have been the one that joined two of the groups shown. The owed lines are the same lines `--compiled-context`'s **OWED** section prints. It is **advisory and there is no second half**: the planner reads it and plans, no child is forced per group, no plan is refused for ignoring it, nothing reaches the supervisor, and the plan validator has never heard of a group. It **implies `--cognition`** and turns it on rather than refusing, because the groups are computed from that state; it therefore needs the same run directory. It adds **nothing to this contract**: no record type, no field, no outcome word, nothing new on the wire. What changes is one planning prompt, visible only in the run's own `model.jsonl` — and only for a turn that staged at all and whose frontier has at least two independent groups; every other run asks the question it would have asked with the flag off, byte for byte. A hint that fails stops for the run, writes one note into `reasoning.jsonl` and leaves the mission exactly as it was.
- `--graph-context` — keep this run's links as a **topology** beside the store, and show the model what it connects to what is owed. Two additions and no more. First, `graph.jsonl` in the run directory beside `reasoning.jsonl`, under the same `JUDAIS_LOBI_RUNS`: the store's own links — a receipt entity *about* a subject, made deterministically from a platform's declaration — written as graph edges carrying each link's own authority and evidence, with a versioned header of its own (the file's shape, the graph's event vocabulary, and the graph package that assigned the edge ids — none of them `schema_version`). Nothing in it is guessed: no model proposal and no value coincidence can enter, so an edge is a *reason to look* and never a finding. Second, the compiled block gains one **RELATED** section: the entities a bounded walk of that topology reaches out from the OWED lines — hydrated around what is owed, so a run with no goals loaded has no section at all — one edge to a line, each naming the relation and the authority it arrived on, capped, budget-participating, and the **first** section the budget drops. It **implies `--compiled-context`** (and through it `--cognition`) and turns both on rather than refusing, because RELATED is a section of that block. It adds **nothing to this contract**: no record type, no field, no outcome word, nothing new on the wire — one more file a run leaves behind, and a change to the model's *input* visible only in `model.jsonl`, with the same warning to a consumer comparing recorded prompts. It **gates nothing**: a graph that fails — harvest, log or walk — costs the topology and the section, writes one note into `reasoning.jsonl`, and leaves the harvest, the view and the mission exactly as they were.
- `--grant` — pre-authorise capability scopes for **this run**, beyond whatever `--profile` grants. Comma-separated inside one value and repeatable across several: `--grant http.read` lets a mission under `safe` fetch a page without opting the whole run up to `ops`, which would also hand it `git.push`, `pip.install` and `fs.delete`. It widens **scopes only** — the sandbox named by `sandbox`, the tools named by `gated` and the skill's closed set are unchanged — and a campaign step narrowed past the grant is still refused, in a sentence naming the grant rather than the profile. A scope no profile names is refused at the door, by name, listing the known set; `*` is refused, because that is `--profile god`. Arrives back as `granted` on `mission_started`.
- `--campaign` — run a **campaign**: a plan of missions. The message is drafted into a `CampaignPlan`, a person approves it, and each step then runs as its own child mission with its own effective scopes, with declared artifacts handed from one step to the next. Implies `--mission`. Every record carries `branch`; the plan rides the first `step_started` as `plan` and each step's files ride its own `step_started` as `artifacts`; `--resume` continues it as a campaign.
- `--campaign-plan` — the same, from a `CampaignPlan` JSON or YAML file rather than a drafted one. Implies `--mission`. With no positional message the plan's own `objective` is the mission's. An unapproved plan ends the run at `awaiting_approval` with the whole plan on the `gate_requested` record, to be answered with `--approve <id>` and carried back with `--approval <id>` — the same mechanism a gated tool call uses, because it is the same kind of stop.
- `--replay` — run a recorded mission **again**, by its `run_id`: the model's replies are served out of that run's `model.jsonl` in order and its tool results out of `tools.jsonl`, so nothing is dialled and nothing is asked. The objective comes off the record, so the positional message may be omitted; a different one is refused. The replayed run is a **new** run directory whose `meta.json` carries `replay_of` and the `drift` between what this run asked and what was recorded — grounding runs fresh over the recorded answer, which is how a grounding change is scored on yesterday's runs. Not `--resume`: that continues an unfinished run against a live model.
- `--version` — print the installed distribution's version and exit **0**. The one flag here that starts no mission and emits no record: it answers *what is deployed on this host*, read from the metadata the installer wrote — the same source `pip show` reads, because asking pip about a name and hoping the thing on `PATH` came from it is not an answer. A checkout being run in place says so in words (`judais-lobi (uninstalled checkout)`) rather than reporting a number out of the source tree, which would answer a different question than the one asked. Published here because a platform that pins a release has to be able to ask the binary which release it got.

## Environment

In `contract.ENV_VARS` order. Where a variable has a flag beside it, it is that
flag's argparse default, so the flag still wins: a consumer that exports one and
passes the other gets the one it passed.

- `MCP_TOKEN` — the tool plane's credential. It credentials the `--mcp-url` server wherever that URL came from, the flag or `MCP_URL`, and one variable is **one** server's secret: with several URLs named it is a refusal rather than a token sent to a plane it was not issued for. A `--mcp-token` beats it, and with no URL at all it is ignored.
- `MCP_CLIENT_NAME` — the name this client is announced under.
- `MCP_URL` — the environment form of `--mcp-url`, and it names **one** server. A `--mcp-url` on the command line *replaces* it rather than adding to it, so a shell that carries one cannot silently make a two-server run out of a one-server command.
- `MCP_STDIO` — the environment form of `--mcp-stdio`, as a command line, and one server likewise.
- `MCP_TIMEOUT_S` — the environment form of `--mcp-timeout`; the flag wins. Unset, blank, garbage or non-positive mean the default: zero is not a value, because a 0-second call timeout is a plane turned off by typo.
- `ELF_PERSONALITY` — a persona file, on any entry point.
- `TAI_PERSONALITY` — the same, on any entry point, and it wins over `ELF_PERSONALITY`.
- `LOCAL_API_BASE` — where the local backend answers.
- `LOCAL_MODEL` — which model it is serving.
- `JUDAIS_LOBI_OUTPUT_PROFILE` — the local backend's output budget when no numeric ceiling is configured: `standard` (default, 8,192 tokens), `synthesis` (16,384), or `extended` (32,768). Unknown or blank values select `standard`. The implicit budget is capped at half the configured or probed context capacity, leaving input room on smaller models; an unknown capacity is not reported as measured. The backend reads the profile at construction, so changing a later run's profile does not mutate another active run. This is endpoint configuration, not a CLI flag.
- `JUDAIS_LOBI_MAX_OUTPUT_TOKENS` — an explicit positive numeric output ceiling, taking precedence over the profile. Unset, blank, garbage or non-positive values select the profile instead. A per-call `max_tokens` remains authoritative. The effective ceiling is reserved before input fitting. Without an explicit numeric ceiling, a reported token-limit stop may raise the reserve within measured headroom, never beyond 32,768 or half the context capacity; it cannot raise an operator's explicit ceiling. Output budgets do not enlarge the model's context window.
- `JUDAIS_LOBI_REASONING_EFFORT` — `low`, `medium` or `high`, sent by the local backend as `reasoning_effort`. Unset or any other word sends nothing.

A token-limited answer can continue for at most two additional text-only model calls, still within the run's step/wall-clock bounds and each request's output ceiling. Usable answer text is retained, including partial answer envelopes; incomplete tool arguments are never repaired into an executable action. Continuation does not repeat tools to regenerate prose. If recovery cannot finish, the result is a partial draft with an incomplete/budget outcome, not a complete answer or raw unfinished JSON. Normal grounding checks still apply to a completed answer. Detection currently uses the usage side channel's stop reason; absent usage/stop metadata is not inferred from text. This is in-run recovery, not a promise of process-restart continuation or a cumulative token-budget enforcer.
- `MISSION_SKILL` — the environment form of `--skill`.
- `MISSION_SWARM` — the environment form of `--swarm`.
- `MISSION_EVENTS` — the environment form of `--events`.
- `MISSION_HISTORY` — the environment form of `--history`.
- `MISSION_APPROVAL` — the environment form of `--approval`; the flag wins.
- `MISSION_SECONDS` — the environment form of `--mission-seconds`; the flag wins. Unset, blank, unparseable or ≤ 0 all mean unbounded, because a mistyped budget that killed the run before its first step would look like a broken harness.
- `MISSION_RESUME` — the environment form of `--resume`.
- `MISSION_REPLAY` — the environment form of `--replay`; the flag wins. Unset and blank both mean a live run, which is every mission until somebody asks for one back.
- `MISSION_PROTOCOL` — the environment form of `--protocol`; the flag wins. Unset and blank both mean `json`, which is what a mission runs under unless somebody asks otherwise.
- `MISSION_STREAM` — the environment form of `--no-stream`, the way round a consumer wants to read it: `off`, `0`, `false`, `no` or `none` turn streaming off and anything else — including unset and blank — leaves it on. The flag wins. It has no effect on a backend that does not declare `supports_streaming`, which is asked first.
- `MISSION_CONTROL` — the environment form of `--control`; the flag wins. Unset and blank both mean no channel, which is a run that can only be stopped by `SIGTERM`.
- `MISSION_NO_GROUNDING` — the environment form of `--no-grounding`; any non-empty value turns the checks off.
- `JUDAIS_LOBI_COGNITION` — the environment form of `--cognition`; any non-empty value turns the shadow store on. The flag wins.
- `JUDAIS_LOBI_COMPILED_CONTEXT` — the environment form of `--compiled-context`; any non-empty value puts the compiled view into each step's model input, and implies `JUDAIS_LOBI_COGNITION`. The flag wins.
- `JUDAIS_LOBI_SWARM_STEERING` — the environment form of `--swarm-steering`; any non-empty value offers a staged turn's planner the independent groups of what is still owed, and implies `JUDAIS_LOBI_COGNITION`. The flag wins.
- `JUDAIS_LOBI_GRAPH_CONTEXT` — the environment form of `--graph-context`; any non-empty value keeps the run's links as a topology in `graph.jsonl` and adds the RELATED section to the compiled view, and implies `JUDAIS_LOBI_COMPILED_CONTEXT`. The flag wins.
- `MISSION_GATE_WAIT` — the environment form of `--gate-wait`; the flag wins. `0` is a value (never wait); unset, blank, garbage or negative mean the default.
- `JUDAIS_LOBI_PROFILE` — the environment form of `--profile`; the flag wins.
- `JUDAIS_LOBI_SANDBOX` — `none` is the environment form of `--unsandboxed`; `bwrap` forces it and refuses on a host without it. The flag wins.
- `JUDAIS_LOBI_AUDIT` — a path moves the audit file; `none`/`off` silences it. Either way `audit_ref` on `mission_started` says which.
- `JUDAIS_LOBI_RUNS` — a path moves the durable run directories; `none`/`off` keeps none at all. Either way `run_id` on `mission_started` is present exactly when there is a transcript to name.
- `JUDAIS_LOBI_APPROVALS` — a path moves the durable approval records; `none`/`off` keeps none, and then a gate carries no `approval_id`.
- `JUDAIS_LOBI_MEMORY` — a directory turns the memory bank **on**; unset, blank, `none`/`off` mean no memory at all, which is the default and is byte-for-byte the harness that had none. With a bank the run's system turn gains a small pinned "core memory" section after the tool catalogue, the objective turn may gain a one-line titles-only hint, and two tools join the catalogue — `memory_recall` (scope `memory.read`, granted by `safe`) and `memory_write` (scope `memory.write`, granted by `dev`). **Nothing new appears on the stream:** a recall and a write are ordinary `tool_call`/`tool_result` records, and no event or field is added.
- `JUDAIS_LOBI_MEMORY_PRINCIPAL` — which partition of that bank a run reads and writes; default `default`. It is **attributed, not authenticated** — this harness has no principal system and will not invent one (the same sentence `core/runtime/approvals.py` says about who decided a gate). It is a filing decision, so that two deployments sharing a directory do not read each other's memory; it is not a security boundary.

The flags that *answer* a gate — `--approve`, `--refuse`, `--decided-by`,
`--note` — are deliberately **not** in the list above. They are an operator's
command and not a spawning surface: a platform that integrates these approvals
calls `core.runtime.approvals.ApprovalStore.decide` from its own process, where
it knows who the person is. Core enforces only that somebody is named.

## The exit contract

- **stdout is prose for a person.** Panels, emoji, the transcript printed after
  the fact. Do not parse it. It changes whenever somebody improves the console
  rendering, which is often.
- **The event sink is the only machine channel.** A consumer uses `fd:` or a
  path, never `-`, so that the rendering and the records never share bytes.
- **Zero events is a failure.** `mission_started` is emitted before the model is
  asked and before the tool plane is touched — before the *first* call, which
  under `--swarm` is the router's and not the first step's — so an empty stream
  means the harness never got that far: a cold model server, a refused token, an
  unreachable endpoint. It is never an empty answer. Report it as a failure
  rather than rendering a blank reply.
- **`mission_finished` always arrives.** It is emitted from a `finally`, so a
  mission killed by an exception still closes its own stream. A stream that
  simply stops is indistinguishable from an agent that is thinking.
- **SIGTERM asks a run to wind up, and it gets to.** The first signal throws the
  mission's cancellation: the loop stops at its next step, keeps its transcript,
  and writes its own `mission_finished` — `incomplete` with
  `reason: "cancelled"` — and only then is the sink flushed and closed. So a
  stopped turn closes its stream with the record that says it is over, rather
  than with the record before it. The default disposition is then restored and
  the signal re-raised, so the exit status is still the signal's rather than a
  spurious clean exit. A **second** SIGTERM does not wait: it flushes, closes and
  dies, so a run stuck in a model call or a subprocess can still be stopped.
- **`--control` is the only channel in.** One JSON object per line, on an
  inherited descriptor (`fd:N`), a FIFO, a path, or stdin (`-`). The vocabulary
  is closed: `{"control": "inject", "text": "…"}` puts a user turn in front of
  the next model call and comes back as `step_started.injected`;
  `{"control": "cancel"}` is the first SIGTERM by another road — `incomplete`
  with `reason: "cancelled"`, transcript kept, `mission_finished` written;
  `{"control": "cancel_step"}` skips the calls of the current step that have
  not been dispatched, tells the model so and asks it again, and never touches
  a tool subprocess that is already running; `{"control": "gate_decision",
  "approval_id": "ap_…", "approve": true, "decided_by": "who", "note": ""}`
  answers a gate the run is standing at, and `decided_by` must name somebody or
  the command is dropped. A malformed line, an unknown word, an `inject` with
  no text or a decision signed by nobody is **dropped with one sentence on
  stderr** and the run carries on; a channel nobody writes to, or one whose
  writer goes away, is not an error. Commands are not events: the run answers
  them by doing the thing, and `injected` is the only trace on the stream.
- **stderr carries the diagnostic**, and its tail is what to show when a mission
  produced no events or stopped without an answer. It is a traceback, and it is
  **scrubbed before it is written** — home directories, this host's name,
  credentials held in the harness's environment and absolute frame paths become
  `<home>`, `<host>`, `<cwd>`, `<site-packages>`, `<stdlib>` and
  `<redacted:NAME>`. You may show it to somebody who is not an operator. It is
  still prose for a person, never a machine channel.
- **Free text on the stream is scrubbed by the same redactor.** `error`,
  `problem`, `reason`, `text`, `caveat`, `detail` and `unsupported` pass through
  `core.redact` at the emitter. `output`, `arguments`, `objective`, `catalogue`,
  `gated`, `tool`, `handle`, `outcome` and `plan` do **not**: they are the
  evidence, the call and the request, and the mission store holds the same bytes
  as `output`. A pane that diffed the two would find them equal, which is the
  point.

## Compatibility

`SCHEMA_VERSION` is carried on every `mission_started`.

- Adding an event, or adding an optional field to an existing event, is a
  **minor** change and does not bump it. That is safe because consumers drop
  record types they do not know.
- **Adding a value to a published vocabulary** — a word in `MODEL_STATES`, a
  word in `OUTCOMES`, a key inside an optional field such as `usage` — is a
  **minor** change and does not bump it either. A consumer meets an unfamiliar
  value exactly where it already meets an unfamiliar record type, and the
  answer is the same: branch if you have a branch, otherwise ignore it and
  render what you had. A test of yours that holds one of these tuples equal to
  your own list will go red on the growth; that is the test telling you a word
  arrived, not the contract breaking. (`OUTCOMES` is a special case with a
  stronger promise — see *the freeze* below, where it is fixed for the whole of
  1.x.)
- Renaming a field, removing one, moving one out of the required set, removing
  or renaming a value in one of those vocabularies, or changing what an
  existing required field means is a **breaking** change and **bumps** it.

## 1.0 — the freeze

*Written 17 August 2026, ahead of v1.0.0. It is a promise, and it takes effect
with that release.*

The rule above says what a bump means. It does not say how often one may
happen, and a consumer cannot plan against a rule that permits a breaking
change every Tuesday. So:

**From v1.0.0, `SCHEMA_VERSION` is frozen for the whole of the 1.x major.**

A 1.x release will not bump it. If a change would require bumping it, the
release is 2.0.0 and carries a new `SCHEMA_VERSION`, announced as such — and
1.x goes on existing, so a platform is never made to move on a schedule that is
not its own.

### What a 1.x consumer may rely on, exactly

For every release `>=1.0.0, <2.0.0`:

- **`SCHEMA_VERSION == 1`.** Assert it at import. It will not move.
- **`EVENTS` only grows.** No event is removed and none is renamed. A record
  type you have never heard of may arrive; drop it, which is what the rule has
  always asked and what your conformance test should record as a decision.
- **`FIELDS` is fixed, event by event.** No required field is renamed, removed,
  moved out of the required set, or given a different meaning. Every field
  named in the tables above will be on every record of that event, for the
  whole major.
- **`OPTIONAL` only grows.** A new optional field may appear on any event at
  any minor release. Read every optional field with a default; never read an
  absent one as a zero, an empty list or a false.
- **`OUTCOMES` is fixed.** The five words are the five words. A sixth would be
  a required field changing meaning for every driver that has an `else` arm,
  which is why cancellation became `reason` beside `incomplete` rather than a
  sixth outcome.
- **`MODEL_STATES` only grows.** No word is removed or renamed, and none
  changes what it means; a word you have never heard of may arrive on a
  `model_state` record's `state` at any minor release. Branch if you have a
  branch for it; otherwise show `detail` and hold it as the model's current
  state until the next `loaded`, which is what the field already asks of you.
- **`CLI_FLAGS` only grows.** No published flag is removed or renamed, and none
  changes what it takes. A spawn line that works on 1.0 works on 1.9.
- **`ENV_VARS` only grows**, on the same terms.
- **`EXIT_CONTRACT` is fixed.** The seven clauses stay, and each goes on
  meaning what it says here. Wording may improve; the promise may not weaken.
  In particular: zero events stays a failure, `mission_finished` still always
  arrives, the first SIGTERM still gets to wind the run up, stdout is still not
  a machine channel, and the diagnostic on stderr is still scrubbed before it
  is written.
- **`conforms()` stays pure and standard-library only**, importing nothing this
  repository owns, so a consumer that cannot import an agent framework can go
  on vendoring that one function.

### What is still allowed to change

Everything that is not on that list, and it is worth being explicit about the
three that surprise people:

- **The console.** stdout is prose for a person and changes whenever somebody
  improves it. It is not in the freeze because it was never in the contract.
- **The prompts.** What the model is shown, how a catalogue is rendered, what a
  correction says. A recorded run may report *drift* against a newer harness;
  that is the recorder doing its job, not a contract break.
- **Everything under `core/` that is not `contract.py`.** Class names, module
  layout, the runner objects. The library façade has its own compatibility
  story; this section is about the wire.

### Why freeze at all

Because the alternative is what a platform actually experiences: a pin it is
afraid to move. A consumer that cannot tell an additive release from a breaking
one treats every release as breaking, stops upgrading, and then runs a harness
nobody is fixing bugs in any more. The freeze is the smallest promise that
makes "take the next 1.x" a decision somebody can make without reading a diff —
and it costs this repository nothing it should have wanted to do anyway, since
every change above is one the compatibility rule already called breaking.

## How to pin

```python
from core.runtime import contract

assert contract.SCHEMA_VERSION == 1        # fails at import, which is cheap

for line in stream:
    record = json.loads(line)
    problems = contract.conforms(record)   # [] when the record is fine
    if problems:
        log.warning("harness contract: %s", "; ".join(problems))
    if record["event"] not in MY_EVENTS:
        continue                           # unknown types are dropped
```

`conforms` is pure and standard-library only. It checks that the record names a
declared event, that every required field for that event is present, and that
any `schema_version` it carries is one this contract understands. It does not
check types and does not object to extra keys — an added optional field is a
minor change, and a checker that failed on one would make every additive release
a breaking one.
