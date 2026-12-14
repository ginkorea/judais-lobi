#!/usr/bin/env python3
import argparse
import contextlib
import os
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, Dict, Mapping
from rich.console import Console
from rich.markdown import Markdown

from core.contracts.schemas import ProfileMode
# The event name only, off the module that owns the vocabulary and imports
# nothing at all — the console echo below switches on it, and a second
# spelling of a record type is how a consumer comes to render nothing.
from core.runtime.contract import ANSWER_DELTA, MODEL_STATE
from core.runtime.provider_config import PROVIDERS

if TYPE_CHECKING:
    from core.runtime.task_state import TaskContext

GREEN = "\033[92m"
RESET = "\033[0m"
console = Console()


def _env_path(name: str):
    """A Path from an env var, or None. Used as an argparse default."""
    value = (os.getenv(name) or "").strip()
    return Path(value) if value else None


def _env_skills(name: str = "MISSION_SKILL"):
    """``MISSION_SKILL`` as the list ``--skill`` now appends to, or None.

    ``os.pathsep``-separated, the separator every other list of paths in
    an environment already uses, so a platform exporting a skill family
    writes what it writes for ``PATH``.  One path with no separator in it
    is one skill, which is what this variable has always meant.

    NOT passed as ``default=`` to an ``append`` action — argparse appends
    to a mutable default, so an operator with ``MISSION_SKILL`` set who
    also typed ``--skill`` would silently run under both, one of them a
    skill they had forgotten was in their shell.  Same trap
    ``--mcp-stdio`` documents; read in :func:`_load_skill` instead, where
    a typed flag simply wins.
    """
    value = (os.getenv(name) or "").strip()
    if not value:
        return None
    found = [Path(part.strip()) for part in value.split(os.pathsep)
             if part.strip()]
    return found or None


def _skill_values(args):
    """Every ``--skill`` this run was given, in order, primary first.

    ONE OWNER of *which skills were named*, because there are now two
    places that ask — :func:`_load_skill`, which loads them, and
    :func:`_campaign_packs`, which wants the primary's pack name — and
    two readings of a repeatable flag drift the moment one of them
    forgets the environment form.

    A typed flag wins outright over ``MISSION_SKILL`` rather than
    extending it: the alternative is an operator who typed one skill and
    ran under two.

    A **scalar** ``args.skill`` is accepted and wrapped, because ``args``
    is not always argparse's: a library caller, a test and
    :mod:`core.eval` all build one by hand, and every one of them wrote
    ``skill="analyst"`` while the flag took a single value.  ``list()``
    over a string is seven skills called ``a``, ``n``, ``a``…, and over a
    ``Path`` it is a ``TypeError`` — both of them a mangling of an
    argument somebody passed correctly for the shape this function used
    to have.
    """
    typed = getattr(args, "skill", None)
    if typed is None or typed == "":
        typed = []
    elif isinstance(typed, (str, Path)) or not isinstance(typed, (list, tuple)):
        typed = [typed]
    return list(typed) or list(_env_skills() or [])


def _env_mcp_timeout(name: str = "MCP_TIMEOUT_S"):
    """The per-call MCP tool timeout from an env var, or None for "the
    default".

    Unlike the gate window, zero is NOT a value here: a 0-second tool call
    is every call refused, silently, which is not a thing anyone asks for
    by that spelling.  Unset/blank/garbage/non-positive → ``None`` → the
    client's own default, so a typo cannot turn the plane off.
    """
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return None
    try:
        seconds = float(raw)
    except ValueError:
        return None
    return seconds if seconds > 0 else None


def _env_gate_wait(name: str = "MISSION_GATE_WAIT"):
    """The in-turn gate window from an env var, or None for "the default".

    Unlike :func:`_env_seconds`, **zero is a value here** — it is the whole
    point of the flag: ``0`` means "do not wait at a gate; end the turn at
    ``awaiting_approval`` and let the decision arrive on a later turn", which
    is what an unattended caller (an eval driver, a batch, an analyst who is
    not looking) needs.  Unset/blank/garbage/negative → ``None`` → the
    default window, so a typo cannot silently turn waiting off.
    """
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return None
    try:
        seconds = float(raw)
    except ValueError:
        return None
    return seconds if seconds >= 0 else None


def _env_seconds(name: str):
    """A positive float from an env var, or None. An argparse default.

    ``None`` for unset, for a blank string, for something that is not a
    number, and for zero or less — every one of which means "nobody asked
    for a wall clock", and none of which is worth refusing a mission over.
    A typo'd ``MISSION_SECONDS=thirty`` running unbounded is the behaviour
    the variable's absence would have given; the same typo taken as a
    budget of nothing would kill the run before its first step, which is
    the failure that looks like a broken harness.

    The flag still wins where both are set, because this is the flag's
    default — the same arrangement every other ``MISSION_*`` pair has.
    """
    raw = (os.getenv(name) or "").strip()
    if not raw:
        return None
    try:
        seconds = float(raw)
    except ValueError:
        return None
    return seconds if seconds > 0 else None


def strip_markdown(md: str) -> str:
    """Convert Markdown to plain text for optional TTS."""
    from io import StringIO
    from rich.console import Console as StrippedConsole
    from rich.text import Text

    sio = StringIO()
    stripped_console = StrippedConsole(file=sio, force_terminal=False, color_system=None)
    stripped_console.print(Markdown(md))
    return Text.from_markup(sio.getvalue()).plain


def _build_agent(AgentClass, args):
    """Return ``(agent, display_name)``.

    ``--personality`` swaps the ``PersonalityConfig`` and nothing else:
    the same ``Agent`` class, the same memory, the same tools.  JudAIs
    and Lobi are untouched — with no flag and neither personality
    variable set (see :func:`_personality_default`), this is the line
    that was here before.
    """
    from core.policy.profiles import select_profile

    # ``--unsandboxed`` resolves to the one word ``select_sandbox`` reads as
    # the opt-out; no flag leaves it ``None``, so ``JUDAIS_LOBI_SANDBOX`` and
    # then the auto path (bwrap when present) still decide. Flag beats env
    # beats auto, in that order, because a flag passed None never reaches the
    # env lookup.
    sandbox_request = "none" if getattr(args, "unsandboxed", False) else None

    # flag > env > default(SAFE), resolved in one place. An unknown value is
    # a refusal at the door — an operator who typed `--profile dveloper`
    # believes they opted up, and a silent fall-through to SAFE would run the
    # agent under fewer permissions than they asked for while saying nothing.
    try:
        profile = select_profile(getattr(args, "profile", None))
    except ValueError as exc:
        raise SystemExit(f"--profile: {exc}")

    # THE MISSION ROOT, and the only place it is decided. A mission is a
    # governed run: it was given an objective, a closed set and a working
    # directory, and the working directory is the whole of what it works
    # on — so the in-process tools (`fs`, `patch`, `git`, `repo_map`) are
    # confined to it, because bwrap isolates subprocesses and never sees
    # them. There is no flag: the root IS the directory the mission was
    # started in, which is already the fact `PatchTool`, `RepoMapTool` and
    # `load_project_config` are built against, and a mission that needs
    # another root is run from there. A chat turn gets `None` and behaves
    # exactly as it always has. See `core.tools.root`.
    root = Path.cwd() if getattr(args, "mission", False) else None

    if not getattr(args, "personality", None):
        return (
            AgentClass(model=args.model, provider=args.provider,
                       sandbox_request=sandbox_request, profile=profile,
                       root=root),
            AgentClass.__name__,
        )

    from core.agent import Agent
    from core.contracts.schemas import PersonalityConfig

    config = PersonalityConfig.from_file(args.personality)
    agent = Agent(
        config=config,
        # `--model` as typed, and nothing else: `Agent` has the config and
        # `resolve_model` owns the order it is consulted in. Answering it
        # here with `or config.default_model` was a second owner, and it
        # answered without knowing which provider was in force — which is
        # how a persona's model name reached another provider's endpoint.
        # See `core.runtime.provider_config.resolve_model`.
        model=args.model,
        provider=args.provider or config.default_provider,
        sandbox_request=sandbox_request,
        profile=profile,
        root=root,
    )
    return agent, config.name


def _transports(args):
    """Every MCP server the flags name, each with its namespace.

    A **list**, and an empty one when no server was named: that is the
    local tool plane — a mission over this package's own built-in tools and
    no server at all.  Whether that is a mission or a mistake is not a
    question this function can answer, because it depends on the closed
    set, which is :func:`_local_plane_or_refuse`'s to read; this one only
    reports what the flags say.

    The flags are repeatable, and the parsing, the namespacing (``mcp``,
    ``mcp2``, … or a ``NAME=`` written on the flag) and the pairing of each
    ``--mcp-token`` with the ``--mcp-url`` in the same position all belong
    to :func:`core.tools.mcp_client.transports_from_args` — one owner,
    because a library caller composing planes has to get the same
    namespaces the CLI gives them or a skill manifest would resolve
    differently depending on who launched the mission.  This adds exactly
    what a *command line* adds: that a refusal is a ``SystemExit``.
    """
    from core.tools.mcp_client import McpServersMisdeclared, transports_from_args

    try:
        return transports_from_args(args)
    except McpServersMisdeclared as exc:
        raise SystemExit(str(exc))


def _local_plane_or_refuse(manifest, bus):
    """A mission with no server: the built-in tools, or a refusal naming
    the ones that are not here.

    **A mission does not need a server.**  It needed one until 1.0's first
    three skills, because the whole tool plane arrived over ``tools/list``
    and a run with no transport had nothing to offer at all.  It is not
    true of a skill whose closed set is ``read_file`` and ``repo_map``:
    those are registered on this package's own bus by
    :class:`core.tools.Tools`, governed by the same profile and the same
    sandbox as everything else, and the server was never in the picture.
    Refusing such a run for want of a transport it does not use is the
    harness refusing itself.

    So the question is not "is there a server" but **"is every tool this
    skill named here"**, and it is asked two ways because a closed set has
    two ways of naming something that is not:

    * an entry written in the **bridge's own namespace** (``mcp.foo``) is a
      server's tool by construction — that prefix is what
      :class:`~core.tools.mcp_client.McpToolBridge` registers under, read
      off the bridge rather than typed here so there is one owner of the
      word.  It is not satisfied by a local tool of the same short name,
      and :meth:`~core.runtime.skills.SkillManifest._sandbox_problems`
      already tells authors so in as many words: the namespaced spelling
      means *that one executes on the server*;
    * any other entry is matched against the bus's registrations with
      :func:`~core.tools.descriptors.same_tool`, the one matcher
      :meth:`~core.runtime.skills.SkillManifest.resolve` uses — so a
      manifest that gets past this door is a manifest that will resolve
      behind it.

    An entry that satisfies neither has to come from somewhere, and the
    somewhere is a server: the refusal says which entries, and what IS
    here, which is the sentence the old blanket refusal was trying to be.

    Optional (``?``) entries are not required to be here, for the reason
    they are not required to be anywhere: the marker means *use it if the
    plane has it*, and a mission whose optional tool is only ever offered
    by a server still runs locally without it.

    With no manifest there is no closed set to check and nothing to
    refuse.  That run is offered every registered tool, which is what a
    ``--mission`` without ``--skill`` has always been — see
    :func:`_mission_tools`, which says so out loud.
    """
    if manifest is None:
        return
    from core.tools.descriptors import same_tool
    from core.tools.mcp_client import McpToolBridge

    bridged = f"{McpToolBridge.DEFAULT_NAMESPACE}."
    lister = getattr(bus, "list_tools", None)
    local = [str(name) for name in lister()] if lister is not None else []
    missing = [entry for entry in manifest.allowed_tools
               if entry not in manifest.optional_tools
               and (entry.startswith(bridged)
                    or not any(same_tool(name, entry) for name in local))]
    if not missing:
        return
    raise SystemExit(
        f"--mission needs a server: skill {manifest.describe()} names "
        f"{', '.join(repr(entry) for entry in missing)}, which "
        f"{'is' if len(missing) == 1 else 'are'} not among this host's own "
        f"tools ({', '.join(local) or 'none'}). Point --mcp-stdio "
        f"'<command>' (or MCP_STDIO) at a server on this host, or --mcp-url "
        f"<url> (or MCP_URL) at one over HTTP. A skill whose closed set is "
        f"entirely built-in needs neither. (An entry written {bridged}… is a "
        f"server's tool by name and a local tool of the same short name does "
        f"not stand in for it.)"
    )


def pack_line(loaded, constraints: int, skill: str) -> str:
    """What a rule pack loaded, in a sentence that claims **only that**.

    ``loaded`` is :attr:`core.runtime.cognition.ShadowCognition.loaded` —
    ``(fields, rules, goals)`` — and *constraints* is how many the pack
    carries.  The counts are always stated; the clauses about what the run
    will now *do* appear only for the halves that are there.

    A pack of constraints alone loads no clause and no goal, and a fixed
    sentence about receipts deriving and goals computing what is owed would
    be the harness reporting work it did not do — the same defect the
    truthiness check on ``shadow.pack`` exists to avoid, one level down.
    Public and separate from the printing so that what the operator is told
    can be stated in a test without running a mission.
    """
    fields, rules, goals = loaded
    does = []
    if rules:
        does.append("receipts now DERIVE through the skill's clauses")
    if goals:
        does.append("the goals compute what is still owed")
    if constraints:
        does.append("a constraint that does not hold is recorded and shown, "
                    "never enforced")
    sentence = "; ".join(does)
    return (f"{rules} rule(s), {goals} goal(s), {constraints} constraint(s) "
            f"and {fields} field declaration(s) from skill {skill}, loaded "
            f"before the first receipt"
            # Capitalised, because it follows a full stop: the clauses are
            # assembled rather than written out, and an assembled sentence
            # that reads like a typo is the cost of assembling it.
            + (f". {sentence[:1].upper()}{sentence[1:]}" if does else "")
            + (". Every clause is in the log, promoted to SKILL authority in "
               "an event of its own" if rules else "")
            + ". None of it gates anything")


def _load_skill(args):
    """The ``--skill`` manifest, or ``None``.

    A refusal here is a ``SystemExit`` and not a warning: an operator who
    named a skill and got a mission run without one would get a
    plausible answer produced by an agent holding the whole bus and none
    of the operational knowledge they meant to supply.

    **THE ONE CALL SITE**, and it now answers two questions rather than
    one: :func:`~core.runtime.skills.resolve_skill` takes **a path, or
    the name of a mission pack this install ships** (``--skill
    analyst``).  A path that exists wins, so every command line that
    named a ``SKILL.md`` before the packs existed does exactly what it
    did; only when nothing is at that path is the argument read as a
    name.  Which packs there are is
    :mod:`core.skills.library`'s to know — this function's contract is
    unchanged, one exception type included, because ``PackError``
    subclasses ``SkillManifestError`` and is refused by the clause that
    was already here.

    **The flag repeats**, and several manifests become one:
    :func:`~core.runtime.skills.compose_manifests` owns what that means
    — first is primary, tools union, strictness unions, one answer shape
    — and this function owns only the resolution of each value and the
    turning of a refusal into a ``SystemExit``.  One value composes to
    itself, unchanged, so every command line that named one skill is the
    run it always was.
    """
    named = _skill_values(args)
    active = getattr(args, "active_skill", None) or []
    if active and not getattr(args, "defer_skills", False):
        raise SystemExit("--active-skill requires --defer-skills")
    if getattr(args, "defer_skills", False) and any(
            getattr(args, flag, False)
            for flag in ("swarm", "campaign", "campaign_plan")):
        raise SystemExit("--defer-skills currently supports direct missions, "
                         "not swarm or campaign execution")
    if not named:
        if getattr(args, "defer_skills", False):
            raise SystemExit("--defer-skills requires at least one --skill")
        return None

    from core.runtime.skills import (SkillManifestError, compose_manifests,
                                     resolve_skill)

    try:
        resolved = [resolve_skill(value) for value in named]
        manifest = compose_manifests(resolved)
        if getattr(args, "defer_skills", False):
            from core.runtime.deferred_skills import DeferredSkills
            args.deferred_skills = DeferredSkills(resolved)
            try:
                args.deferred_skills.select(active)
            except ValueError as exc:
                raise SystemExit(f"--active-skill: {exc}") from None
        return manifest
    except SkillManifestError as exc:
        raise SystemExit(f"--skill: {exc}")


def _grants_of(args):
    """``--grant`` as a tuple of scopes, or a refusal at the door.

    THE ONE CALL SITE, for the reason :func:`_load_skill` is one: an
    operator who typed ``--grant shel.exec`` and got a run without the
    scope would watch a mission be refused for a capability they believe
    they granted, and the refusal would name the *profile* rather than
    their typo.  :func:`~core.policy.profiles.parse_grants` owns which
    words are scopes; this turns its ``ValueError`` into the ``SystemExit``
    every other bad flag gets.
    """
    from core.policy.profiles import parse_grants

    try:
        return parse_grants(getattr(args, "grant", None))
    except ValueError as exc:
        raise SystemExit(str(exc))


def _campaign_packs(args, personality):
    """``(templates, packs)`` for a campaign run under ``--skill <pack>``.

    The task templates a plan's steps may name, and the persona a step
    under each pack is given.  Empty for a mission whose ``--skill`` is a
    path rather than an installed pack, and empty when there is no skill —
    a plan may then still name the kernel's own workflows, which is
    February's campaign unchanged.

    :mod:`core.skills.library` is asked which packs exist and what a pack's
    files are; nothing here parses one.  A pack that will not load is not a
    reason to refuse a campaign that never named a template, so the failure
    is quiet and the validator's ``unknown_workflow`` is what an operator
    hears if their plan did name one.
    """
    from core.runtime.campaign import templates_of

    # The PRIMARY skill's, when several were named. A campaign step is
    # given one persona and one pack's templates, and the pack a composed
    # mission belongs to is the one whose name, version and answer shape
    # it carries — the same first-is-primary rule `compose_manifests`
    # applies to everything else a mission has exactly one of.
    named = _skill_values(args)
    name = str(named[0]).strip() if named else ""
    if not name or Path(name).expanduser().exists():
        return {}, {}
    try:
        from core.skills import library

        if name not in library.packs():
            return {}, {}
        pack = library.load(name)
    except Exception:
        return {}, {}
    return templates_of(pack), {name: personality}


def _at_a_terminal() -> bool:
    """Whether a person is here to edit a plan in ``$EDITOR``.

    Both halves, because both are required and each fails differently: no
    ``EDITOR`` is a deployment that never configured one, and no tty is a
    mission spawned by another program — and opening an editor on a pipe is
    a subprocess that never returns, which for a spawned mission is a hang
    rather than a refusal.  When this is ``False`` a campaign's plan goes
    to the durable approval store and the run ends at
    ``awaiting_approval``, which is a thing a platform can answer.
    """
    import sys

    return bool(os.getenv("EDITOR")) and sys.stdin.isatty() \
        and sys.stdout.isatty()


def _drafted_campaign(objective, model, manifest):
    """``--campaign "<mission>"``: a plan drafted by the model.

    :func:`~core.campaign.planner.draft_campaign_plan` is the one owner of
    the drafting prompt and of reading a plan out of a reply, and it is
    asked through ``model.plain`` — **the model with no tools declared** —
    for the reason the router, the planner, the gates and the synthesizer
    are: a model handed a function namespace answers a request for JSON
    with a tool call.

    The menu it may pick from is the installed packs' task templates plus
    the kernel's workflows, which is the same vocabulary
    :class:`~core.runtime.campaign.CampaignRunner` validates against — a
    drafter offered a name the validator then rejects burns a re-draft on
    the harness's own inconsistency.  Nothing is dispatched off the back of
    this: the plan goes to approval, whoever approves it.
    """
    from core.campaign.planner import draft_campaign_plan
    from core.runtime.campaign import templates_of

    names = set()
    try:
        from core.kernel.workflows import list_workflows
        names.update(list_workflows())
    except Exception:                           # pragma: no cover - defensive
        pass
    try:
        from core.skills import library
        names.update(templates_of(*(library.load(pack)
                                    for pack in library.packs())))
    except Exception:                           # pragma: no cover - defensive
        pass

    def chat_fn(messages):
        return model.plain(messages)

    try:
        return draft_campaign_plan(objective, chat_fn=chat_fn,
                                   available_workflows=sorted(names))
    except ValueError as exc:
        raise SystemExit(
            f"--campaign: the model did not produce a usable CampaignPlan "
            f"({exc}). Write one and pass --campaign-plan <file>.")


def _resolve_gates(wanted, offered):
    """``--gate-tool`` names as the bus dispatches them, or a refusal.

    One question, one answer.  :func:`~core.tools.descriptors.same_tool`
    is this harness's rule for *"are these the same tool"*, already
    shared by :meth:`SkillManifest.resolve`, ``MissionRunner._near_miss``
    and the grounding ignore rule.  A gate was the last surface still
    asking it with ``in``, and exact membership is a rule the consumer
    cannot satisfy: TAIPAN passes the wire spelling off its own tool
    table (``compute_cancel_job``) while the bridge namespaces what it
    discovers (``mcp.compute_cancel_job``).  So every gate matched
    nothing, the ``🔒 gated:`` line never printed, and the call somebody
    was meant to approve was dispatched like any other.

    An unresolvable gate is a **refusal**, at the door, like a manifest
    naming a tool the server does not have.  Dropping it quietly is how
    the bug above stayed quiet for as long as it did: an operator who
    asked for a gate and got a mission without one has been told the
    opposite of what happened, by a run that looks perfectly normal.
    """
    from core.tools.descriptors import same_tool

    offered = list(offered)
    resolved, problems = [], []
    for name in wanted:
        matches = [candidate for candidate in offered
                   if same_tool(candidate, name)]
        if len(matches) == 1:
            if matches[0] not in resolved:
                resolved.append(matches[0])
        elif matches:
            problems.append(
                f"{name!r} matches {len(matches)} offered tools "
                f"({', '.join(sorted(matches))}); name it with its namespace "
                f"so the mission gates the intended one")
        else:
            problems.append(f"{name!r} is not a tool this mission offers")
    if problems:
        raise SystemExit(
            "--gate-tool: " + "; ".join(problems)
            + ".\nOffered: " + (", ".join(offered) or "(none)")
            + "\n\nA gate that names nothing is refused rather than ignored: "
              "a mission that runs without the gate you asked for is the one "
              "outcome you did not ask for.")
    return resolved


def _decide_approval(args):
    """``--approve``/``--refuse``: answer a gate, and exit.  Not a mission.

    A decision is a write from **outside** the run that asked, which is the
    whole reason the request is a file rather than a socket.  So this path
    builds no agent, opens no MCP transport, asks no model and emits no
    events: it resolves the store, calls
    :meth:`~core.runtime.approvals.ApprovalStore.decide`, says what happened
    and returns.  A run that could answer its own gate would not be a gate,
    and the cheapest way to guarantee it cannot is for the answering code to
    share nothing with the running code.

    ``--decided-by`` is required by :meth:`decide` and not by argparse, so the
    refusal a person sees is the one sentence this framework has an opinion
    about — a decision names who made it — rather than a usage block.  Core
    cannot check that the name is a *person*: there is no identity layer here
    and one invented would be a guess at the platform's.  A platform that
    knows who clicked calls the library instead of this command.
    """
    from core.runtime.approvals import (
        APPROVALS_ENV, ApprovalError, default_approval_store,
    )

    approve = bool(getattr(args, "approve", None))
    wanted = getattr(args, "approve", None) or getattr(args, "refuse", None)
    flag = "--approve" if approve else "--refuse"
    store = default_approval_store()
    if store is None:
        raise SystemExit(
            f"{flag}: this deployment keeps no approval records "
            f"({APPROVALS_ENV} is set to a disabling word), so there is "
            f"nothing to decide. A decision has to be readable from outside "
            f"the run that asked for it.")
    try:
        approval = store.decide(
            wanted, approve=approve,
            decided_by=getattr(args, "decided_by", "") or "",
            note=getattr(args, "note", "") or "")
    except ApprovalError as exc:
        raise SystemExit(f"{flag}: {exc}")

    verb = "APPROVED" if approve else "REFUSED"
    console.print(
        f"✅ {approval.approval_id} {verb} by {approval.decided_by} at "
        f"{approval.decided_at} — {approval.tool}({approval.arguments})",
        style="green" if approve else "yellow")
    if approve:
        # The exact next command, because the widening is narrow enough to be
        # easy to get wrong: this id, this once, and only if the run actually
        # calls the tool.
        console.print(
            f"   Resume the work with:  --mission --approval "
            f"{approval.approval_id} '<the objective>'\n"
            f"   It lifts {approval.tool} out of that ONE run's gated set and "
            f"is spent the moment the tool is dispatched.",
            style="cyan")
    else:
        console.print("   Nothing was called, and nothing will be.",
                      style="yellow")
    return 0


def _load_history(args):
    """The ``--history`` turns, or ``[]``.  Refusals are ``SystemExit``.

    A file and not an argv string, for the same reason ``--mcp-token``
    prefers the environment: a conversation can be many kilobytes, and
    argv is world-readable in ``/proc/<pid>/cmdline`` on a shared host.
    The analyst's prior questions do not belong in ``ps`` output.

    Refused loudly rather than dropped, because a dropped history is the
    bug this flag fixes wearing a different hat: the operator believes
    the agent has the conversation, and the agent answers cold.
    """
    path = getattr(args, "history", None)
    if not path:
        return []

    import json

    from core.runtime.mission import validate_history

    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise SystemExit(f"--history: cannot read {path}: {exc}")
    try:
        turns = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SystemExit(
            f"--history: {path} is not valid JSON ({exc.msg} at line "
            f"{exc.lineno}). Expected an array of "
            f'{{"role": "user"|"assistant", "content": "..."}} objects.'
        )
    try:
        return validate_history(turns)
    except ValueError as exc:
        raise SystemExit(f"--history: {path}: {exc}")


def _task_context(args: argparse.Namespace) -> "TaskContext | None":
    """Caller-bound private task handoff; never read from conversation text."""
    import json
    from core.runtime.task_state import TaskContext, TaskHandoff, TaskScope
    owner, thread = getattr(args, "task_owner", ""), getattr(args, "task_thread", "")
    source, target = getattr(args, "task_state_in", None), getattr(args, "task_state_out", None)
    if getattr(args, "no_task_state", False):
        if owner or thread or source or target:
            raise SystemExit("--no-task-state cannot be combined with scoped task flags")
        return None
    if bool(owner) != bool(thread) or ((source or target) and not (owner and thread)):
        raise SystemExit("scoped task handoff requires both --task-owner and --task-thread")
    try:
        scope = TaskScope(owner, thread) if owner and thread else None
    except ValueError:
        raise SystemExit("task owner and thread must be nonempty caller identifiers") from None
    handoff = None
    if source is not None:
        try:
            with source.open("rb") as stream:
                raw = stream.read(4097)
            if len(raw) > 4096:
                raise ValueError("handoff exceeds pointer bound")
            handoff = TaskHandoff.from_record(json.loads(raw))
        except (OSError, ValueError, TypeError):
            raise SystemExit("--task-state-in: private handoff pointer is unavailable or invalid") from None
    try:
        return TaskContext(scope=scope, handoff=handoff)
    except ValueError:
        raise SystemExit("--task-state-in: handoff does not match caller owner/thread") from None


def _recorded_task_context(args: argparse.Namespace, flags: Mapping[str, Any],
                           current: "TaskContext | None") -> "TaskContext | None":
    """Restore a recorded mode, never a recorded identity or authorization.

    Recordings predating task state retain their legacy namespace and seed.
    An explicit opt-out cannot silently alter an enabled run during resume.
    """
    enabled = flags.get("task_state_enabled", False)
    if type(enabled) is not bool:
        raise SystemExit("recorded task-state mode is invalid")
    if not enabled:
        if current is not None and current.scope is not None:
            raise SystemExit("recorded no-state mode cannot import a scoped task handoff")
        args.no_task_state = True
        return None
    if current is None:
        raise SystemExit("resume/replay must retain the recorded enabled task-state mode")
    return current


def _mission_protocol(args) -> str:
    """``"json"`` or ``"native"``, or a refusal naming the two words.

    Empty — the flag's default, and what an unset ``MISSION_PROTOCOL``
    leaves — means ``json``, and it means it *here* rather than in the
    parser on purpose: ``--resume`` has to tell "nobody said" from
    "somebody said json", because a resumed run takes its protocol off its
    own record and a flag defaulting to a word would refuse every native
    resume that did not restate it.

    A word that is neither is a :class:`SystemExit` and not a fallback. A
    typo silently read as the default would run the protocol the operator
    did not ask for and file the result under the one they did.
    """
    from core.runtime.mission import JSON_PROTOCOL, PROTOCOLS

    wanted = (getattr(args, "protocol", "") or "").strip().lower()
    if not wanted:
        return JSON_PROTOCOL
    if wanted not in PROTOCOLS:
        raise SystemExit(
            f"--protocol: {wanted!r} is not a protocol this harness speaks. "
            f"Choose one of: {', '.join(PROTOCOLS)}.")
    return wanted


#: What ``MISSION_STREAM`` has to say to turn the streamed model call off.
#: Spelled as words a person types rather than as a single one, because the
#: variable reads as a switch and half of anybody's guesses at "off" are in
#: this set.  Anything else — including unset, including a typo — leaves
#: streaming ON, which is the safe direction: the worst an unrecognised
#: value costs is the deltas a consumer was going to get anyway.
STREAM_OFF = frozenset({"off", "0", "false", "no", "none"})


def _stream_is_off() -> bool:
    """``MISSION_STREAM``'s answer, read as ``--no-stream``'s default.

    Unset and blank both mean **on**, which is what every mission ran
    under from the release this arrived in.  Read at parser construction
    like every other environment default here, so a caller that exports
    the variable and passes the flag gets the flag.
    """
    return os.getenv("MISSION_STREAM", "").strip().lower() in STREAM_OFF


def _mission_streams(args, client) -> bool:
    """Whether this run's model calls stream.  On unless something says no.

    Two questions, in this order, because only one of them is a
    preference.  **Can** the backend stream — ``supports_streaming``, read
    through ``getattr`` with a ``False`` default like every other
    capability question here, because a library caller may hand ``Agent``
    any client and one that never heard of capabilities has not declared
    it.  And **should** it — ``--no-stream``, whose argparse default is
    already ``MISSION_STREAM``'s answer, so the flag wins over the
    variable the same way every other pair on this surface does.

    Turning it off is not a downgrade and needs no warning: the mission
    runs the identical loop, the ``answer`` record arrives at the identical
    moment, and what a consumer loses is the fragments before it.
    """
    if getattr(args, "no_stream", False):
        return False
    return bool(getattr(getattr(client, "capabilities", None),
                        "supports_streaming", False))


class _ProgressiveAnswer:
    """Print ``answer_delta`` fragments as they arrive, and nothing else.

    The mission's console rendering happens after the run — the steps, the
    grounding line, the answer — which on a minutes-long mission means a
    person watches a blank terminal for the whole of the last turn.  The
    fragments are already on the stream by then; this puts them on stdout
    as well, under the same header the finished answer gets.

    **The text printed is the text emitted**, straight off the record and
    therefore already through :func:`core.redact.scrub_record` — the
    console and the stream must not disagree about what an answer said,
    and a second scrub here would be a second owner of that rule.

    The final rendering is untouched.  What is printed live is a preview
    of a provisional decode; what is printed at the end is
    ``transcript.answer`` as Markdown, including any caveat the grounding
    path appended, and that is the line a person reads.
    """

    def __init__(self, console, style: str, name: str):
        self._console = console
        self._style = style
        self._name = name
        self._open = False

    def __call__(self, record: Dict[str, Any]) -> None:
        if record.get("event") == ANSWER_DELTA:
            if not self._open:
                self._console.print(f"🧞 {self._name}: ", style=self._style,
                                    end="")
                self._open = True
            self._console.print(str(record.get("text") or ""),
                                style=self._style, end="")
            return
        if self._open:
            # Any other record closes the line. The `answer` that follows
            # the fragments is the usual one, but a rejected reply or a
            # tool call does the same job: the next thing printed must not
            # continue somebody's half-streamed sentence.
            self._console.print("")
            self._open = False
        if record.get("event") == MODEL_STATE:
            # The pane's "why is nothing happening" line. A healthy call
            # emits no `model_state` at all, so this prints only when there
            # is a reason to wait — and `loaded` when the wait ends.
            word = record.get("state")
            after = record.get("retry_after_s")
            since = record.get("since_s")
            detail = record.get("detail")
            self._console.print(
                ("✅ model: loaded" if word == "loaded" else f"⏳ model: {word}")
                + (f" after {since:g}s" if since else "")
                + (f" — {detail}" if detail else "")
                + (f" (the server asks for {after:g}s)" if after else ""),
                style=self._style if word == "loaded" else "yellow")


def _watchers(*observers):
    """Fan one record out to each observer, or ``None`` when there are none.

    The sink goes FIRST wherever both are passed.  ``MissionRunner._emit``
    wraps the whole call in one ``try`` — an observer that throws must not
    end a mission — so an ordering that put the console before the machine
    channel would let a rich markup error cost a consumer the record.
    """
    kept = [observer for observer in observers if observer is not None]
    if not kept:
        return None
    if len(kept) == 1:
        return kept[0]

    def fan(record):
        for observer in kept:
            observer(record)

    return fan


def _mission_tools(manifest, discovered, style, bus=None):
    """The mission's tool subset: the skill's closed set, or everything.

    With no manifest this is the whole bridge, which is what the mission
    path did before skills existed.  It is a fallback and not a default
    posture — ``MissionRunner``'s own contract asks for a subset, and a
    governed deployment supplies one in a manifest.

    ``bus`` is passed so the resolve can see what the mission would
    actually be isolated by: a manifest whose closed set names a
    code-plane tool has to declare ``sandbox: bwrap``, and a manifest
    that declares it has to *get* it.  Read through
    :func:`~core.runtime.skills.sandbox_name`, which is the smallest
    seam available today (``ToolBus.sandbox``) and the line to rewire
    when sandbox selection becomes explicit.
    """
    if manifest is None:
        console.print(
            "⚠️  No --skill: the mission is offered every discovered tool. "
            "A skill manifest supplies the closed set and the operational "
            "knowledge that goes with it.",
            style="yellow",
        )
        return list(discovered)

    from core.runtime.skills import SkillToolsUnavailable, sandbox_name

    try:
        return manifest.resolve(discovered, sandbox=sandbox_name(bus))
    except SkillToolsUnavailable as exc:
        raise SystemExit(f"--skill: {exc}")


#: The argv-derived facts a run's metadata carries, and the deliberate
#: absence of two.  ``--mcp-url`` and ``--mcp-stdio`` are NOT here: a URL can
#: carry a token in its query string and a stdio command line can carry one as
#: an argument, and a run directory outlives the process that was handed it.
#: The transport a mission used is recoverable from the audit log of what it
#: called; a credential written into `meta.json` is a credential on somebody's
#: disk next month.
#:
#: ``no_grounding`` is here for the reason the others are, and one more: it
#: is the only flag that changes what an ANSWER is worth.  A run directory
#: whose answers were never checked and a run directory whose answers passed
#: are otherwise identical — both carry no ``grounding`` record — and the
#: second is a fact and the first is an absence.  Recorded, so the question
#: "was this checked" is answerable from the run rather than from whoever
#: remembers the unit file.
RUN_META_FLAGS = (
    "mission_steps", "provider", "model", "profile", "unsandboxed", "skill",
    "swarm", "events", "control", "history", "gate_tool", "temperature",
    "top_p", "seed", "no_grounding", "defer_skills", "active_skill",
)

#: The step ceiling a mission runs under when nobody says otherwise: **none**.
#:
#: Zero, and zero means no ceiling — the same thing an unset
#: ``--mission-seconds`` means about the clock, and the same thing
#: ``mission_started.max_steps: 0`` says on the wire.
#:
#: It was ``8``, and eight was doing two jobs: it stopped an endless loop, and
#: it decided that no question was worth a ninth turn.  Only the first is a
#: job a framework can do, and it is done now by
#: :mod:`core.runtime.supervisor` — which watches for a run REPEATING itself
#: rather than for a run being long, so a mission that needs forty turns takes
#: forty and a mission that asks the same question three times is reviewed on
#: the third.
#:
#: Still a constant rather than an argparse ``default=`` because
#: ``--mission-steps`` has to be distinguishable from its own default: on
#: ``--resume`` the number means *this many further steps* and its absence
#: means *the total the run was started with* (see
#: :meth:`core.runtime.resume.Recorded.total_steps`).
DEFAULT_MISSION_STEPS = 0

#: How many plane-declaration disagreements are printed before the block
#: says how many more there are.  One renamed tool or one stale envelope
#: key can produce a note per tool of a large plane, and a screen of yellow
#: at the top of a run is a block an operator learns to skip — which costs
#: exactly the finding it exists to deliver.  The count on the first line is
#: always exact, and with ``--cognition`` on every one of them is in
#: ``reasoning.jsonl``: this bounds the RENDERING and never the record, the
#: same trade the compiled view's budget makes.
DECLARATION_NOTE_CAP = 20


def _run_meta_flags(args) -> dict:
    """How this mission was spawned, as the run's own index over itself.

    Apart from the version-sensitive task-state mode, only flags actually given:
    a metadata file listing every
    default is a file in which the two settings somebody chose are invisible.
    Read through ``getattr`` so a caller building an ``args`` of its own —
    the tests do — is not obliged to carry the whole parser's surface.
    """
    given = {"task_state_enabled": not bool(getattr(args, "no_task_state", False))}
    for flag in RUN_META_FLAGS:
        # `skill` goes through `_skill_values` and not through `getattr`,
        # because the environment form is no longer an argparse default:
        # a run started from `MISSION_SKILL` alone would otherwise index
        # itself as having had no skill, which is the one thing a reader
        # of a run directory most wants to know it was under.
        value = (_skill_values(args) if flag == "skill"
                 else getattr(args, flag, None))
        if value in (None, "", False, []):
            continue
        # argparse owns these Path positions. Normalize them at this typed
        # boundary, before strict capture serialization, never with default=str.
        if flag == "skill":
            value = [os.fspath(item) if isinstance(item, Path) else item for item in value]
        elif flag == "history" and isinstance(value, Path):
            value = os.fspath(value)
        given[flag] = value
    return given


# ── the six objects a mission IS, one builder each ──────────────────────────
#
# `Run(personality, plane, bounds, store, observer, model)` is the library
# API — `judais_lobi` re-exports exactly those seven names — and everything
# below this line is the CLI being a **client** of it: argparse resolves the
# flags, six functions turn what it resolved into the six objects, and
# `_mission` hands them to the same `Run` a platform builds by hand in six
# lines (`PLATFORMS.md`, README §"Library API").  There is no CLI loop and
# no library loop; there is one loop and two callers.
#
# One function per object, so a reader looking for "where does --gate-wait
# land" finds `_bounds_of` and nothing else.  Each takes the facts it owns
# and NOTHING else — no `args`, no `elf`, no console: a builder handed the
# whole command line would be a seventh place a flag can be read, which is
# the arrangement `ROADMAP.md` §3 calls one owner per fact and which the
# thirty-parameter constructor these replace was an argument against.
#
# The imports are inside the functions, like every other import in this
# module: `judais --help` must not pay for the mission runtime.


def _personality_of(system_message, history, validator, critic, manifest,
                    memory=None, deferred_skills=None):
    """What the model is told, and what it is held to."""
    from core.runtime.run import Personality

    return Personality(
        system_message=system_message,
        history=history,
        grounding=None if deferred_skills is not None else validator,
        critic=None if deferred_skills is not None else critic,
        deferred_skills=deferred_skills,
        # The memory bank is what the model is TOLD it may remember and
        # recall — core blocks in the system turn, a titles-only hint beside
        # the objective, two tools on the plane — so it is this object's.
        memory=memory,
        # The manifest is the only thing here that knows what the platform
        # is called to `import`, and it is a fact about what the model is
        # TOLD, which is what this object owns. Without a manifest the
        # planner is not offered the code+sdk rung at all — withheld rather
        # than guessed.
        sdk_import=manifest.sdk_import if manifest else "",
    )


def _plane_of(bus, tool_names, gated, manifest, plane_changed, grants=()):
    """The only way out, and who may say yes to it.

    ``admits`` and ``plane_changed`` are the two hooks a plane that changes
    under a running mission needs: the manifest decides whether a name the
    bus grew is inside the closed set (with no manifest the run was already
    offered the whole bridge, so whatever it grew is offered too), and
    ``_redeclare`` keeps the native protocol's function namespace in step
    with the catalogue.

    ``grants`` is ``--grant``, already parsed and refused at the door by
    :func:`~core.policy.profiles.parse_grants`.  Applied here, through
    :meth:`~core.runtime.run.ToolPlane.grant`, because the plane is the one
    object that owns both directions of what a run may ask for — ``grant``
    widens and ``narrow`` constrains — and a widening applied anywhere else
    would be a second surface for governance.  An empty tuple returns the
    plane unchanged, which is every run nobody widened.
    """
    from core.runtime.results import RESULT_TOOL
    from core.runtime.run import ToolPlane

    return ToolPlane(
        bus=bus,
        offered=tool_names,
        store_tool=RESULT_TOOL,
        gated=gated,
        admits=manifest.admits if manifest else None,
        plane_changed=plane_changed,
    ).grant(grants)


def _bounds_of(max_steps, deadline, cancel, control, gate_wait_s, supervisor):
    """Everything that can stop this run, in one object.

    All six are an operator's or a person's: a ceiling they asked for, a
    clock they asked for, a signal they sent, a channel they opened, how
    long a gate may wait for them — and the supervisor, which is what
    replaced the step budget and is therefore in the list of things that
    end a run.  Nothing here is set by this harness on its own behalf.
    """
    from core.runtime.run import Bounds

    return Bounds(
        max_steps=max_steps,
        deadline=deadline,
        cancel=cancel,
        control=control,
        gate_wait_s=gate_wait_s,
        supervisor=supervisor,
    )


def _store_of(run_store, run_id, recorder, approvals, ticket, cognition=None, task=None):
    """What survives the process: the log, the recording, the decisions.

    The recorder is named here even though nothing in the loop reads it
    off this object — it wraps the model and the bus at this function's
    caller's seam, before either reaches the six.  Stating it is what
    makes :class:`~core.runtime.run.Store` an honest answer to "what is
    durable about this run", which is the question it exists to be the
    one owner of.

    ``cognition`` is the same answer for ``--cognition``'s
    ``reasoning.jsonl``: a fourth file in the same directory, under the same
    variable, durable in the same sense.  Unlike the recorder the loop does
    read this one off the object — that reading *is* the attachment, and
    :mod:`core.runtime.cognition` says where and why.  ``None``, which is
    the default and every run that did not ask for it, is the harness
    exactly as it was.
    """
    from core.runtime.run import Store

    return Store(runs=run_store, run_id=run_id, recorder=recorder,
                 approvals=approvals, ticket=ticket, cognition=cognition, task=task)


def _observer_of(store, *sinks):
    """Every record out, and the one place redaction happens.

    Store-first: the durable log is written before a watcher is told, so a
    record a consumer saw is a record the transcript has.  ``None`` sinks
    are dropped at the door, so a run with no ``--events`` and no
    streaming emits into a store and nothing else.
    """
    from core.runtime.run import Observer

    return Observer(*sinks, store=store)


def _model_of(chat_fn, plain_chat_fn, protocol, window, streaming, json_mode,
              usage_fn, tool_calls_fn, rate, recover_output_budget=None):
    """The client, the protocol, and the side channels.

    Two functions and not one: ``plain`` is the same model with **no tools
    declared**, and it is what the supervisor, the router, the planner, the
    gates and the reading tier ask their questions through — a question
    answered with a tool call is the failure it exists to prevent.  Both go
    through the same recorder and the same replay, so a run with a review
    in it replays with the review in it.
    """
    from core.runtime.run import Model

    return Model(
        ask=chat_fn,
        plain=plain_chat_fn,
        protocol=protocol,
        window=window,
        streaming=streaming,
        # Whether the caller may ask for a JSON-shaped reply. Asked of the
        # CLIENT, by the caller: the client is the object that knows which
        # backend it is, and a backend that cannot constrain its decoder is
        # the default.
        json_mode=json_mode,
        usage_fn=usage_fn,
        tool_calls_fn=tool_calls_fn,
        rate=rate,
        recover_output_budget=recover_output_budget,
    )


def _run_mission(elf, args, name, style):
    """:func:`_mission`, with its last traceback scrubbed on the way out.

    A mission is spawned by another program.  When it dies of something
    nobody handled, the only thing that program has to show a person is
    stderr — ``EXIT_CONTRACT["diagnostic"]`` says so — and the interpreter's
    own default writes that traceback with every absolute path on this host
    in it.  That is the leak that had TAIPAN's location sweep deferred rather
    than written.

    So the outermost frame of mission mode catches, renders the traceback
    through the same redactor the stream uses
    (:func:`core.redact.scrub`), writes it to stderr itself, and exits
    non-zero.  ``SystemExit`` and ``KeyboardInterrupt`` are **not** caught:
    the first is a refusal that already said what was wrong, and the second
    is a person, not a defect.
    """
    import sys
    import traceback

    from core.redact import scrub

    try:
        with _recording(args):
            return _mission(elf, args, name, style)
    except Exception:
        sys.stderr.write(scrub(traceback.format_exc()))
        sys.stderr.flush()
        raise SystemExit(1)


def _say_capture(text: str) -> None:
    import sys
    sys.stderr.write(text + "\n")
    sys.stderr.flush()


@contextmanager
def _recording(args):
    """The host's recording of this mission, held open while it runs.

    ``--capture fd:N`` records beside the mission: nothing waits for the host
    and a channel that is missing or fails costs the recording only
    (:mod:`core.runtime.capture_beside`).

    With ``--capture-root`` and ``--capture-until`` the mission's own files
    live in the host's governed directory, and each is written only after the
    host has masked it (:mod:`core.runtime.capture_scope`).  If that cannot
    START, the mission runs without it and says so; its files then go to a
    private directory that is removed at the end, because the governed one
    holds masked files only.  Once started it cannot be dropped part way: the
    run's files are there and only the host can open them.

    Yields at once when the flags are absent or a caller already holds the
    recording, so it may be entered around the agent and again inside.
    """
    descriptor = getattr(args, "capture", "")
    if (not descriptor or getattr(args, "_session_capture", None) is not None
            or getattr(args, "_capture_settled", False)):
        yield
        return
    args._capture_settled = True
    try:
        if not getattr(args, "capture_root", ""):
            from core.runtime.capture_beside import BesideCapture, report
            args._beside_capture = beside = BesideCapture(descriptor)
            try:
                yield
            finally:
                del args._beside_capture
                _say_capture(report(beside.close()))
            return
        from core.runtime.capture import CaptureUnavailable, SocketCapture
        from core.runtime.capture_scope import bind_capture
        port = None
        scope = contextlib.ExitStack()
        try:
            port = SocketCapture(descriptor)
            scope.enter_context(bind_capture(port, args.capture_root,
                                             expires_at=getattr(args, "capture_until", None)))
        except CaptureUnavailable:
            if port is not None:
                port.close()
            from core.runtime.capture_beside import report
            _say_capture(report({"recorded": 0, "channel": "channel_unavailable"}))
            with _outside(args.capture_root):
                yield
            return
        try:
            with scope:
                args._session_capture = port
                yield
        finally:
            port.close()
            del args._session_capture
    finally:
        del args._capture_settled


def _captured_mission(AgentClass, args):
    """Open the recording around the agent as well as the mission.

    The agent's tools must not inherit the socket, and a governed directory is
    bound before any store opens.  Where the files are governed, a failure is
    reported without its text, which the host has not masked.
    """
    governed = False
    try:
        with _recording(args):
            governed = getattr(args, "_session_capture", None) is not None
            elf, name = _build_agent(AgentClass, args)
            return _run_mission(elf, args, name, getattr(elf, "text_color", "cyan"))
    except SystemExit as refusal:
        if governed and isinstance(refusal.code, str):
            raise SystemExit("The governed mission did not start; check its host channel and directory.") from None
        raise
    except Exception:
        if governed:
            raise SystemExit("The governed mission could not start; its error text is withheld.") from None
        raise


@contextmanager
def _outside(root):
    """Files the environment aims into *root* go to a directory that is removed."""
    import tempfile
    aimed = [name for name in ("JUDAIS_LOBI_RUNS", "JUDAIS_LOBI_AUDIT",
                               "JUDAIS_LOBI_APPROVALS", "JUDAIS_LOBI_MEMORY")
             if Path(os.environ.get(name) or os.devnull).is_relative_to(root)]
    before = {name: os.environ[name] for name in aimed}
    with tempfile.TemporaryDirectory(prefix="judais-unrecorded-") as private:
        for name in aimed:
            os.environ[name] = str(Path(private) / Path(before[name]).relative_to(root))
        try:
            yield
        finally:
            os.environ.update(before)


def _reconcile_approvals(approvals, orphaned):
    """Abandon the pending approvals of the runs just judged orphaned.

    :meth:`~core.runtime.approvals.ApprovalStore.reconcile` shipped in 0.9.0
    with no caller and a docstring saying why: nothing in this repository
    could yet say which runs were alive, and a liveness check that guessed
    would abandon live requests — a refusal nobody made.  This is the
    caller, and *orphaned* is the answer to the question it was waiting for:
    the ids :func:`~core.runtime.resume.reconcile_orphans` has just closed
    by the rule this harness states out loud: no ``mission_finished``,
    nobody holding the run's lock (:meth:`core.durable.RunStore.held`), and
    not this process's own run.

    **Only those.**  Every other run stays in the live set, and that is not
    caution, it is the feature working: a run that stopped at
    ``awaiting_approval`` a minute ago is *finished* and not orphaned, and
    its pending record is precisely what ``--approve`` and then
    ``--approval`` on the next turn are for.  Abandoning approvals for
    "every run that is not this one" would make the gate unanswerable — the
    next mission to start would refuse the decision the last one asked for.

    Nothing happens when nothing was orphaned, so an ordinary run does not
    read the approvals directory at all.  A pending record naming no run is
    left alone by ``reconcile`` itself: it was not asked by a run this can
    answer for.
    """
    if approvals is None or not orphaned:
        return []
    dead = {str(run) for run in orphaned}
    live = [approval.run_id for approval in approvals.pending()
            if approval.run_id and approval.run_id not in dead]
    return approvals.reconcile(live)


def _mission(elf, args, name, style):
    """Discover tools over MCP, bridge them, and let the model choose.

    Everything the agent can reach in a mission arrives through
    ``tools/list`` and is dispatched through the agent's own ToolBus.
    No store, path or compute plane is touched from here.

    What the model is *told* comes from two files and no code: the
    persona (``--personality``) and the skill manifest (``--skill``).
    This function joins them in that order — who you are, then what you
    are doing — and supplies neither.
    """
    from contextlib import nullcontext

    from core.durable import RUNS_ENV, open_run_store
    from core.budgets import Budgets, Cancellation, Deadline
    from core.redact import scrub
    from core.runtime.approvals import (
        APPROVALS_ENV, ApprovalError, default_approval_store, resolve,
    )
    from core.runtime.context_window import MissionWindow
    from core.runtime.control import ControlChannel
    from core.runtime.declarations import PlaneDeclarations
    from core.runtime.grounding import GroundingConfig, GroundingValidator
    from core.runtime.mission import (
        ANSWER_FUNCTION, AWAITING_APPROVAL, CANCELLED, JSON_PROTOCOL,
        NATIVE_PROTOCOL,
    )
    from core.runtime.cognition import (GRAPH_LOG, REASONING_LOG,
                                        open_shadow)
    from core.runtime.mission_stream import (
        close_on_sigterm, exit_as_signalled, open_sink,
    )
    from core.runtime.replay import (
        MODEL_LOG, TOOLS_LIVE, TOOLS_RECORDED, Recorder, ReplayExhausted,
        ReplayRefused, open_for_replay,
    )
    from core.runtime.resume import (
        ResumeRefused, open_for_resume, orphan_window, rebuild,
        reconcile_orphans,
    )
    from core.runtime.campaign import (
        CampaignRefused, CampaignRunner, plan_from_file, resumed_campaign,
    )
    from core.runtime.results import RESULT_TOOL
    # THE LIBRARY. Everything this function does after argparse is build the
    # six objects this class takes and hand them over — see the six builders
    # above `_run_mission`, and `judais_lobi`, which re-exports exactly these
    # names for a platform doing the same thing by hand.
    from core.runtime.run import Run
    from core.runtime.supervisor import (
        REJECTIONS as SUP_REJECTIONS, REPEATS as SUP_REPEATS,
        REVIEWS as SUP_REVIEWS, STALE_STEPS as SUP_STALE, STUCK, Supervisor,
    )
    from core.runtime.usage import PricingTable
    from core.tools.mcp_client import (
        DEFAULT_TIMEOUT_S as MCP_DEFAULT_TIMEOUT_S, McpFleet, McpUnavailable,
        McpConnectionError)

    manifest = _load_skill(args)
    # At the door with the manifest and the history, and for the same
    # reason: a scope that is not a scope is a typo, and finding out about
    # it when the tool it was meant to reach is refused sends the operator
    # after the profile instead of after the word they mistyped.
    grants = _grants_of(args)
    # The word, validated at the door; whether this run may speak it is
    # settled below, once `--resume` has had its say about which protocol
    # the run actually is.
    protocol = _mission_protocol(args)
    # Read and validated BEFORE the connection, like the grounding grammar
    # below: a malformed history is a refusal at the door, not a mission
    # that runs to completion answering questions nobody quite asked.
    history = _load_history(args)
    # And so is the approval. `resolve` refuses anything that is not an
    # approved, unspent record and NAMES the state it found — pending is not
    # a yes nobody got round to, spent is not a second yes. At the door for
    # the same reason as the history: an operator who pasted the wrong id
    # finds out in a second rather than after the model has been asked.
    approvals = default_approval_store()
    try:
        ticket = resolve(approvals, getattr(args, "approval", "") or "")
    except ApprovalError as exc:
        raise SystemExit(f"--approval: {exc}")
    # A replay serving recorded tool results dials NOTHING, and that is the
    # whole of what makes it runnable on a laptop with no server and no GPU.
    # So the transports are not asked for at all — `_transports` reads the
    # flags, and a replay's plane is the recording's. `--replay-tools
    # live` takes the ordinary path and needs a server like any other
    # mission whose closed set names one.
    replay_id = (getattr(args, "replay", "") or "").strip()
    replay_tools = (getattr(args, "replay_tools", "") or TOOLS_RECORDED).strip()
    offline = bool(replay_id) and replay_tools == TOOLS_RECORDED
    bus = elf.tools.bus
    #: Every server the flags named — none, one, or several, each with the
    #: namespace its tools take on the bus. A list from here down, because
    #: composing a platform's plane with ours is one command line and not
    #: one mission each: `--mcp-stdio`/`--mcp-url` are repeatable.
    servers = [] if offline else _transports(args)
    #: Whether this run's tool plane is THIS PACKAGE'S OWN — no server, no
    #: recording, just the descriptors `core.tools.Tools` registers. The
    #: three first-party skills that ship at 1.0 run here, and so does a
    #: `--mission` with no `--skill` and no server. The refusal for a closed
    #: set that names something this host has not got is inside, at the
    #: door, where every other refusal a mission can meet is answered.
    local_plane = not servers and not offline
    if local_plane:
        _local_plane_or_refuse(manifest, bus)

    # Said out loud, both ways round. A path tells an operator where to look
    # when somebody asks what this mission called; the absence of one is the
    # more important announcement, because an unaudited run is a decision
    # (JUDAIS_LOBI_AUDIT=off) and it should never be discovered afterwards by
    # finding an empty directory. The same fact rides the machine channel as
    # `mission_started.audit_ref`.
    from core.policy.audit import AUDIT_ENV

    if bus.audit_ref:
        console.print(f"🧾 audit: {bus.audit_ref}", style=style)
    else:
        console.print(
            f"🧾 audit: DISABLED — nothing this mission calls will be "
            f"recorded. Unset {AUDIT_ENV} (or point it at a path) to restore "
            f"the default",
            style="yellow",
        )

    # The durable transcript, opened BEFORE the connection for the same
    # reason the event sink is: a run that never reached a server is exactly
    # the run somebody comes looking for afterwards, and it has to have left
    # a directory. The store hands out the id — this function never mints one
    # — so there is one owner of "which run is this" and a consumer reading
    # `mission_started.run_id` can find the directory without guessing.
    #
    # Said out loud both ways round, like the audit line above it: a path
    # tells an operator where to look, and the absence of one is the more
    # important announcement, because keeping no transcript is a decision
    # (JUDAIS_LOBI_RUNS=off) and not a thing to discover later from an empty
    # directory.
    capture = getattr(args, "_session_capture", None)
    run_store = open_run_store() if capture is None else open_run_store(capture=capture)
    if getattr(args, "_session_capture", None) is not None and run_store is None:
        raise SystemExit("--capture requires the existing durable run store")
    task_context = _task_context(args)
    if task_context is not None and task_context.scope is not None and run_store is None:
        raise SystemExit("scoped task handoff requires a durable JUDAIS_LOBI_RUNS store")
    run_id = ""
    # What this mission is about and how many steps it may spend, resolved
    # here because `--resume` can change both: the objective comes off the
    # recorded run, and the budget is a TOTAL for that run rather than a
    # fresh allowance for this process.
    objective = args.message
    # `--campaign-plan` is read HERE and not beside the runner, because a
    # campaign's objective is a **field of the plan**: an operator who
    # names a plan file and types no message means the objective somebody
    # wrote and is about to approve, not an empty one. Reading the file is
    # a refusal at the door like every other bad argument — no server
    # dialled, no run directory minted.
    planned = None
    if args.campaign_plan is not None:
        try:
            planned = plan_from_file(args.campaign_plan)
        except Exception as exc:
            raise SystemExit(f"--campaign-plan: {scrub(str(exc))}")
        objective = objective or planned.objective
    # `max(0, ...)` and not `max(1, ...)`: **0 is no ceiling**, which is what
    # `mission_started.max_steps` and `mission_finished.max_steps` mean by it
    # and what `DEFAULT_MISSION_STEPS` is. Clamped at 1, `--mission-steps 0`
    # became the tightest possible ceiling — one turn — which is the opposite
    # of what an operator typing the harness's own word for "unbounded" asked
    # for, and it read as a run that failed after one step.
    max_steps = (DEFAULT_MISSION_STEPS if args.mission_steps is None
                 else max(0, int(args.mission_steps)))
    resume_id = (getattr(args, "resume", "") or "").strip()
    recorded = None
    replay = None

    if replay_id:
        if getattr(args, "defer_skills", False):
            raise SystemExit("--defer-skills does not yet support recorded replay")
        # The same door `--resume` has, and for the same reason: every
        # refusal a replay can meet — no store, no such run, no model log,
        # no recorded plane, the wrong objective — is answered before a run
        # directory is minted and before a loop is built.
        try:
            replay = open_for_replay(run_store, replay_id,
                                     objective=args.message,
                                     tools=replay_tools)
        except ReplayRefused as exc:
            raise SystemExit(f"--replay: {exc}")
        if replay.meta.meta.get("flags", {}).get("defer_skills"):
            raise SystemExit("recorded replay of deferred-skill missions is not yet supported")
        task_context = _recorded_task_context(args, replay.meta.meta.get("flags", {}), task_context)
        objective = replay.objective
        # The run's, not this command line's — the recorded messages were
        # made in one protocol's shape and the loop about to be handed them
        # back has to be reading that shape.
        protocol = replay.protocol or protocol
        # A NEW run, always. See the module docstring of core.runtime.replay:
        # a replay emits the whole stream, and appending it to the log it was
        # made from would give one run two openings and two endings.
        run_id = run_store.create(meta={
            "objective": objective,
            "flags": _run_meta_flags(args),
            "replay_of": replay.run_id,
            "replay_tools": replay.tools,
        }).run_id
        console.print(
            f"🔁 replay of {replay.run_id} — {len(replay.calls)} recorded "
            f"model call(s), tools {replay.tools}"
            + (", nothing dialled" if replay.recorded_tools else "")
            + f"; this run is {run_id}",
            style=style,
        )
    elif resume_id:
        # Every refusal a resume can meet is answered here — before the
        # server is dialled and before the model is asked — for the reason
        # `--skill` and `--history` are read at the door. The worst of them
        # is the objective mismatch: a resume of the wrong run looks
        # exactly like a run continuing.
        try:
            recorded = open_for_resume(
                run_store, resume_id, objective=args.message,
                # What was TYPED, not what `_mission_protocol` resolved: an
                # unstated protocol takes the run's own, and the door
                # refuses only a stated one that disagrees with the record.
                protocol=(getattr(args, "protocol", "") or "").strip().lower())
        except ResumeRefused as exc:
            raise SystemExit(f"--resume: {exc}")
        run_id = recorded.run_id
        task_context = _recorded_task_context(args, recorded.meta.meta.get("flags", {}), task_context)
        previous_deferred = bool(recorded.meta.meta.get("flags", {}).get("defer_skills"))
        if previous_deferred != bool(getattr(args, "defer_skills", False)):
            raise SystemExit("--resume must retain the recorded --defer-skills mode")
        if getattr(args, "defer_skills", False) and recorded.staged:
            raise SystemExit("--defer-skills cannot resume a staged mission")
        if previous_deferred:
            initial = recorded.meta.meta.get("flags", {}).get("active_skill", [])
            supplied = getattr(args, "active_skill", None) or []
            if supplied and supplied != initial:
                raise SystemExit("--resume must retain the recorded --active-skill selection")
            try:
                args.deferred_skills.select(initial)
            except ValueError as exc:
                raise SystemExit(f"--resume: {exc}") from None
        objective = recorded.objective
        max_steps = recorded.total_steps(args.mission_steps)
        # The run's, not this command line's. The replay rebuilds the
        # model's own turns in the shape they were made in, and the loop
        # about to send them has to be reading that shape back.
        protocol = recorded.protocol
        console.print(
            f"⏩ resume: {run_id} — {recorded.spent_steps} step(s) already "
            f"recorded, {max_steps} total for this run"
            + (f", stopped at a gate on {recorded.outcome}"
               if recorded.outcome else ""),
            style=style,
        )
        if recorded.staged:
            # Off the record and not off this command line, exactly as the
            # protocol above is. A staged run continues as a staged run
            # whether or not `--swarm` was typed: its plan is checkpointed,
            # the steps it has left are on it, and handing those steps to
            # the direct loop would restart the mission rather than
            # continue it.
            done = sum(1 for entry in recorded.steps_done
                       if entry.get("outcome") in ("ok", "failed"))
            console.print(
                f"🐝 swarm: the recorded run was STAGED — "
                f"{len(recorded.plan)} planned step(s), {done} settled; the "
                f"remaining ones run from the checkpointed plan and the "
                f"router and the planner are not asked again",
                style=style,
            )
    elif run_store is not None:
        # `objective` and the flags, and NOT the transport: an --mcp-url can
        # carry a token in its query string and an --mcp-stdio command line
        # can carry one as an argument, and this directory outlives the
        # process. `created_at` on the record is when the run started, so
        # nothing here restates it.
        run_id = run_store.create(meta={
            "objective": args.message,
            "flags": _run_meta_flags(args),
        }).run_id
        console.print(
            f"🧾 run: {run_id} — {run_store.directory(run_id)}", style=style)
    else:
        console.print(
            f"🧾 run: NOT RECORDED — this mission leaves no durable "
            f"transcript and cannot be replayed or resumed. Unset "
            f"{RUNS_ENV} (or point it at a path) to restore the default",
            style="yellow",
        )

    # WHETHER THIS BACKEND CAN SPEAK IT, before anything is dialled and
    # before the model is asked. The native protocol is nothing but two
    # capabilities — the tools declared as functions, and a decoder
    # constrained to them — so a backend that does not have them cannot
    # run it, and a mission that asked for the constrained decoder and
    # silently got prose would be MEASURED as the protocol it was not
    # running. That is the one outcome an experiment must not produce, so
    # this is a refusal naming both the capability and the way out, and
    # never a downgrade. Read through `getattr` with False defaults, like
    # every other capability question here: a library caller may hand
    # `Agent` any client, and one that never heard of capabilities has not
    # declared these.
    native = protocol == NATIVE_PROTOCOL
    if native and replay is not None:
        # Not asked of a backend that is not going to be asked anything.
        # The capability check exists so a run cannot be MEASURED as a
        # protocol it was not running; a replay is not running a protocol,
        # it is serving replies that were made under one, and refusing it
        # because this laptop's endpoint is cold would refuse the one
        # machine the whole feature was built to run on.
        console.print(
            f"🔤 protocol: {NATIVE_PROTOCOL} — off the recording, not off "
            f"this command line; the backend is never asked",
            style=style,
        )
    elif native:
        capabilities = getattr(elf.client, "capabilities", None)
        missing = [capability for capability in ("supports_tool_calls",
                                                 "supports_tool_choice_required")
                   if not getattr(capabilities, capability, False)]
        if missing:
            raise SystemExit(
                f"--protocol {NATIVE_PROTOCOL}: this backend "
                f"({getattr(elf.client, 'provider', '?')} / {elf.model}) "
                f"does not declare {' and '.join(missing)}. Run with "
                f"--protocol {JSON_PROTOCOL} — the default, and what every "
                f"mission ran under until now — or point --provider at a "
                f"backend that declares them.")
        console.print(
            f"🔤 protocol: {NATIVE_PROTOCOL} — the tools are declared as "
            f"functions and every reply is a call to one of them; finishing "
            f"is a call to mission_answer. A reply that does not parse and a "
            f"tool name nobody offers are unrepresentable rather than "
            f"caught, and arguments are checked against each tool's own "
            f"schema before it is dispatched",
            style=style,
        )

    # THE CLAIM, taken before anything is reconciled and held for the life of
    # this process. It is what makes "is anybody running this?" answerable by
    # the kernel rather than guessed from a clock: a sibling `judais --mission`
    # starting while this one stands at a gate for five minutes reads the lock
    # and leaves the run alone. See `core.durable.RunHold`. Best effort — a
    # filesystem that will not take a lock leaves the heartbeat, which is what
    # keeps the fallback clock honest — and released in the `finally` below.
    run_hold = None
    if run_store is not None and run_id:
        try:
            run_hold = run_store.hold(run_id)
        except Exception:                       # pragma: no cover - defensive
            run_hold = None

    # Every mission closes the logs of the runs nobody else will. A run
    # directory with no `mission_finished` leaves a follower waiting on a
    # stream that stopped mid-sentence. Which runs those are is asked of the
    # LOCK — a free lock is a dead run — with the staleness clock as a first
    # filter and as the fallback where there is no flock to read; the run this
    # process is about to work on is excluded outright besides.
    reconciled = reconcile_orphans(run_store, live=run_id)
    if reconciled:
        console.print(
            f"🧾 reconciled: {len(reconciled)} orphaned run(s) — no "
            f"`mission_finished`, nobody holding them, and untouched for "
            f"over {int(orphan_window())}s, so each log is closed as "
            f"`incomplete`: {', '.join(reconciled)}",
            style="yellow",
        )
        # And the other half of an orphan: a gate it stopped at. The record
        # is a question addressed to a person about a run that is gone, and
        # left pending it can still be answered yes — `--approval` would
        # then widen the closed set of some LATER mission on the strength of
        # a decision made about a dead one. Abandoning is a refusal, not a
        # pass; see `_reconcile_approvals` for why it reaches only the runs
        # the staleness rule just closed.
        abandoned = _reconcile_approvals(approvals, reconciled)
        if abandoned:
            console.print(
                f"🧾 reconciled: {len(abandoned)} approval(s) abandoned — "
                f"the run that asked is one of the orphans above, so the "
                f"request is refused rather than left answerable: "
                f"{', '.join(a.approval_id for a in abandoned)}",
                style="yellow",
            )

    # Parsed BEFORE the connection, so an unusable regex or an unknown key is
    # a refusal at the door rather than at the end of an 11,000-second
    # mission. The validator itself is built twice: once here so `--skill`
    # can refuse, and again below once the offered set is known, because
    # `offering()` needs the tools the bus actually resolved.
    try:
        grounding = (GroundingConfig.from_mapping(manifest.grounding)
                     if manifest else None)
        validator = GroundingValidator.from_config(grounding)
    except ValueError as exc:
        raise SystemExit(f"--skill: {exc}")
    # `--no-grounding`, and it is applied HERE — after the door-check and
    # before anything is built from the config.
    #
    # The block is still PARSED, so an unusable regex or an unknown key is
    # still a refusal at the door. What is dropped is everything built from
    # it: `GroundingValidator.from_config` is not called with it below (the
    # `offering()` pass at the tool-resolution site reads `grounding is not
    # None`), and neither is the critic. So one flag is the whole of "no
    # checks, no second opinion, no repair turn" — a deployment cannot get
    # half of it, and a skill cannot switch a piece of it back on.
    #
    # WHY A DEPLOYMENT WOULD ASK FOR THAT. TAIPAN's hosted mission pane,
    # 6 September 2026, owner's ruling on two live turns: "im good with we
    # remove the figure-grounding. some hallucinations might be better", and
    # on the second — a correct web-search answer rewritten by the repair
    # turn into a list of identifiers and claims — "it was good and then the
    # checks ruined it". The measured failure is not that the checks are
    # wrong about grounding; it is that a CONVERSATIONAL turn ("what tools do
    # you have", "what is trending in Vietnam") is not a finding, its figures
    # come from the tool CATALOGUE rather than from a tool RESULT, and a
    # repair turn spent on one destroys an answer that was already right.
    #
    # This does NOT delete the skills' `grounding:` blocks, and it must not:
    # they are read by other agents against the same skills, and they are
    # what `--skill` refuses on. It is a deployment saying this surface does
    # not spend a turn on them. A deployment that drafts governed findings
    # leaves the flag off, and the checks are exactly what they were.
    if getattr(args, "no_grounding", False):
        grounding = None
        validator = None
    # The second opinion, built below once the offered set is known and only
    # where the manifest asked for one. Named here so the runner construction
    # can read it whether or not that happened.
    critic = None

    deferred_skills = getattr(args, "deferred_skills", None)
    system_message = "\n\n".join(
        part for part in (elf.system_message, manifest.prompt
                          if manifest and deferred_skills is None else "")
        if part and part.strip()
    )

    def _function_schemas(names):
        """The offered tools as OpenAI function schemas, or ``[]``.

        **Declaring these is what stops a harmony model from 500ing the
        server.** gpt-oss emits its tool intent as a native header —
        ``to=functions.catalog_search_assets`` — whatever the prompt asks for.
        With no ``tools`` in the request there is no function namespace to
        resolve that against, and vLLM fails parsing its OWN model's output:

            500  unexpected tokens remaining in message header: Some("to=")

        Proven on 10 Aug against a live lease: identical body, 500 with no
        tools, ``finish_reason='tool_calls'`` with them. It is also why Goose
        never hit this and Tai hit it every single time — Goose declares tools
        and Tai did not.

        Declared from the bus rather than restated here, for the reason
        ``MissionRunner.catalogue`` gives: a second copy of a tool's contract
        disagrees with the first the day a server changes a description.

        PROBED 10 Aug 2026 against the live lease (vLLM **0.14.1** serving
        ``openai/gpt-oss-20b``; ``{"version":"0.14.1"}`` off ``/version``).
        Both grammar constraints the OpenAI schema defines are **supported**:

        * ``response_format={"type": "json_object"}`` returned
          ``{"answer": 42}`` — valid JSON, clean finish;
        * ``tool_choice="required"`` returned a well-formed native call,
          ``catalog_search_assets({"text": "assets we hold"})``, with
          ``content`` null and ``tool_calls`` populated.

        **This closes a whole failure class at zero token cost.** On the 10
        August suite Tai spent two turns on a malformed tool name and two more
        on invalid JSON before recovering, out of a budget of eight — a
        quarter of the mission burned on protocol rather than on the question.
        Neither mistake is representable under those flags: the decoder cannot
        emit a name outside the namespace, nor JSON that does not parse.

        Deliberately NOT wired here yet. It was probed the same day the
        grounding control was turned on, and enabling both at once would make
        the measured delta unattributable to either. It is the next commit,
        and the probe is recorded here so nobody has to lease a card to
        rediscover it.
        """
        schemas = []
        for name in names:
            info = bus.describe_tool(name)
            if "error" in info:
                continue
            parameters = info.get("input_schema") or {
                "type": "object", "properties": {}}
            schemas.append({"type": "function", "function": {
                "name": name,
                "description": info.get("description") or "",
                "parameters": parameters}})
        return schemas

    declared: list = []

    def _redeclare(offered) -> None:
        """Re-render the declared function namespace from *offered*.

        THE SEAM for a plane that changes under a running mission, and it
        is one function with two callers: once below, when the closed set
        is first resolved, and again from
        :class:`~core.runtime.mission.MissionRunner`'s ``plane_changed``
        hook every time the runner's offered set moves.  ``chat_fn`` reads
        ``declared`` on every call, so the next native request declares
        exactly what the catalogue in the system turn now lists — a
        decoder constrained to a namespace that is one tool behind is a
        model that cannot call the tool the prompt just told it about.

        The runner owns *what is offered now* and this owns *how a tool is
        declared to a server*; the hook carries names across that line and
        nothing else.  ``RESULT_TOOL`` is dropped because ``chat_fn``
        declares the mission's own store itself, and a function name
        declared twice in one request is a request nobody should send.
        """
        declared[:] = _function_schemas(
            [name for name in offered if name != RESULT_TOOL])

    # SAMPLING, AND THE DECISION NOT TO CHOOSE ONE FOR YOU.
    #
    # Until 11 August 2026 no temperature, top_p or seed was set anywhere on
    # this path. The request carried `model`, `messages`, `tools` and
    # `tool_choice` and nothing else, so every mission ran at whatever the
    # server defaults to — ~1.0 for gpt-oss — and no configuration had ever
    # been run twice. Every measured difference between two arms sat on top of
    # unmeasured sampling variance of unknown size.
    #
    # These flags do NOT change that default, and that is deliberate. Pinning
    # `temperature=0` would make the agent easier to measure by making it a
    # different agent: it collapses the noise instead of measuring it, and the
    # thing shipped would no longer be the thing scored. The noise floor has
    # to be taken at the sampling the product actually runs at, or it is not a
    # floor. What was missing was not a temperature but the ABILITY to state
    # one and to see what went out — "server default" is a setting nobody
    # chose and a vLLM upgrade can move it with nothing in any log.
    #
    # So: unset by default, explicit when passed, and on the wire either way
    # where the recorder's `llm.request` layer captures it. Pinning one is a
    # pre-registered arm with its own prediction, not a Round 0 edit — the
    # same attribution discipline the decode probe above is held to.
    sampling = {name: value for name, value in (
        ("temperature", getattr(args, "temperature", None)),
        ("top_p", getattr(args, "top_p", None)),
        ("seed", getattr(args, "seed", None)),
    ) if value is not None}
    if sampling:
        console.print(
            "🎲 sampling: "
            + ", ".join(f"{k}={v}" for k, v in sorted(sampling.items()))
            + " — pinned for this run; unset means the server's own default",
            style=style)

    # ON, unless the backend cannot or the operator said not to. A streamed
    # call returns an iterator of frames instead of a string, and
    # `MissionRunner` takes either — see `_model_reply`, which drains the
    # frames into `answer_delta` records and hands the loop the same reply
    # string it has always had. `plain_chat_fn` below deliberately does NOT
    # stream: its callers are the swarm's router, planner, gates and
    # synthesizer, which read one small JSON object or one paragraph and
    # have nowhere to put a fragment.
    # A recording holds the reply, not the frames it arrived in, so a replay
    # has nothing to stream and says so rather than pretending. The `answer`
    # record arrives identically — the same sentence `--no-stream` carries.
    streaming = replay is None and _mission_streams(args, elf.client)
    if replay is not None:
        console.print(
            "📝 streaming: off for a replay — a recording holds the reply "
            "and not the fragments it arrived in, so there are no "
            "answer_delta records; the answer record is the whole of it "
            "either way",
            style=style)
    if streaming:
        console.print(
            "📝 streaming: the answer goes out in fragments as the model "
            "writes it (answer_delta), and the answer record that follows "
            "is still the whole of it — --no-stream / MISSION_STREAM=off "
            "turns this off and changes nothing else",
            style=style)

    replay_model = None

    def _note_drift(drift):
        """The first divergence, said out loud as it is found.

        An INFO line and not a refusal — see the `core.runtime.replay`
        module docstring on why there is no `--replay-loose`. Only the
        console: the run's own record of the drift is written once, in
        the `finally` below, which runs on every way out of this function
        including a SIGTERM and a refusal. Writing it here as well would
        be a second owner of one fact.
        """
        console.print(f"🔀 {drift.get('detail', 'replay drift')}",
                      style="yellow")

    def _ask(messages, **extra):
        """The ONE call to the backend, and therefore the one seam.

        Everything a model call is — the messages, the tool schemas, the
        sampling, whether it streams — arrives here as arguments, which
        is what lets the recorder write the request down and the replay
        serve it back without either of them knowing which of the two
        functions below made it.  Splitting the recorder across
        ``chat_fn`` and ``plain_chat_fn`` would be two copies of one
        rule, and the swarm's six-of-ten grounding fields are what that
        looks like a month later.
        """
        return elf.client.chat(model=elf.model, messages=messages, **extra)

    # Where `usage_fn` and `tool_calls_fn` read their two side channels: the
    # backend on a live run, the ReplayModel on a replayed one, which sets
    # `last_usage` and `last_tool_calls` for exactly this reason. One name,
    # so the two functions below do not each have to know about replay.
    side = elf.client
    mission_ask, plain_ask = _ask, _ask
    if replay is not None:
        replay_model = replay.model(on_drift=_note_drift)
        side = replay_model
        mission_ask = replay_model.serving("mission")
        plain_ask = replay_model.serving("plain")

    # The recorded plane goes on FIRST, under the recorder below, so that
    # what gets written down is what the loop was actually served. Two
    # proxies rather than two hooks on ToolBus: the bus serves chat turns
    # and kernel roles as well as missions, and neither recording nor
    # replay is any of its business.
    if replay is not None and replay.recorded_tools:
        bus = replay.bus(bus)

    # The recorder goes OUTSIDE the replay rather than instead of it: a
    # replayed run is a run, and its directory holds its own model.jsonl
    # and tools.jsonl so it can be scored, read and replayed like any
    # other. Nothing is recorded when the run store is off — the same
    # switch that keeps no transcript keeps no recording.
    recorder = None
    if run_store is not None and run_id:
        recorder = Recorder(run_store, run_id, side=lambda: (
            getattr(side, "last_usage", None),
            list(getattr(side, "last_tool_calls", []) or [])),
            capture=getattr(args, "_session_capture", None),
            beside=getattr(args, "_beside_capture", None))
        mission_ask = recorder.wrap(mission_ask, kind="mission")
        plain_ask = recorder.wrap(plain_ask, kind="plain")
        bus = recorder.bus(bus)
        console.print(
            f"🎞  recording: {run_store.directory(run_id) / MODEL_LOG} — "
            f"every model call with its reply and side channels, and every "
            f"tool dispatch with its typed payload, so this run can be "
            f"replayed. As sensitive as the transcript beside it, under the "
            f"same {RUNS_ENV}: credentials are taken out and NOTHING else "
            f"is, because the rest is the model's exact input",
            style=style)

    # The shadow, beside the recording and under the same switch: it is a
    # file in the run directory, so a run keeping no transcript keeps no
    # reasoning either, and `--cognition` on a silenced store is said out
    # loud rather than left to look like it worked. Nothing downstream
    # branches on it — it rides `Store` and the loop feeds it. See
    # `core.runtime.cognition`: with the flag off there is no object, and
    # with it on the only thing that changes about this run is that file.
    #
    # `--compiled-context` IMPLIES `--cognition` and does not refuse without
    # it: the view is compiled from the shadow's own state, so asking for
    # the view is asking for the state, and a harness that made a person
    # type both would be charging them for an implementation detail. Turned
    # on here rather than written back onto `args`, so that what the
    # operator typed stays what the operator typed.
    #
    # `--graph-context` IMPLIES `--compiled-context` one door further in, for
    # the same reason: RELATED is a section OF the view, so asking for the
    # section is asking for the block, and the block is compiled from the
    # state. One flag typed, three switches on, and the same rule about
    # `args` — an implication is resolved here, never written back.
    graphing = bool(getattr(args, "graph_context", False))
    compiling = bool(getattr(args, "compiled_context", False)) or graphing
    # `--swarm-steering` implies `--cognition` for `--compiled-context`'s
    # reason and by the same arithmetic: the groups are a read of the
    # shadow's own frontier, so asking for the hint is asking for the
    # state, and charging an operator for that implementation detail would
    # be this harness making them type both.
    steering = bool(getattr(args, "swarm_steering", False))
    shadow = None
    if getattr(args, "cognition", False) or compiling or steering:
        if run_store is not None and run_id:
            try:
                # `resumed` is what makes a short log readable: a resumed
                # run's earlier receipts were re-recorded, not dispatched,
                # so this shadow never saw them and says so in the log.
                # See `core.runtime.cognition.open_shadow`.
                # The pack rides in on the COMPOSED manifest, which is the
                # only honest source: `--skill` repeats, the merge is where
                # two packs become one, and a door that read the primary's
                # block would run a mission under half the rules its
                # operator asked for. `None` for a run with no skill and for
                # a skill that wrote no `cognition:` — the shadow the flag
                # alone has always been.
                shadow = open_shadow(run_store, run_id,
                                     resumed=recorded is not None,
                                     compiling=compiling,
                                     steering=steering,
                                     graphing=graphing,
                                     cognition_block=(manifest.cognition
                                                      if manifest else None))
            except Exception as exc:
                # The one call into the shadow that is NOT already total:
                # `open_shadow` reads a log a previous process wrote and
                # refuses one it cannot trust — a version from the future,
                # a file whose header never made it to the disk. Refusing
                # is right, and refusing the MISSION for it would not be:
                # this is the module whose whole claim is that a run does
                # not change because of it. Said out loud, and the run goes
                # on with no shadow at all rather than with half of one.
                console.print(
                    f"🧩 cognition: NOT running — {scrub(str(exc))}. The "
                    f"mission runs exactly as it would have; the existing "
                    f"{REASONING_LOG} is left untouched"
                    + (" — and with no store there is no state to compile, "
                       "so --compiled-context is off with it and this run's "
                       "prompts are the prompts it would have had"
                       if compiling else "")
                    + (" — and with no store there is no frontier to "
                       "partition, so --swarm-steering offers the planner "
                       "nothing either" if steering else ""),
                    style="yellow")
            else:
                reasoning_path = run_store.directory(run_id) / REASONING_LOG
                console.print(
                    f"🧩 cognition: {reasoning_path} — a shadow store of "
                    f"what this run's receipts assert, written beside the "
                    f"transcript and read by nothing: no prompt, no call "
                    f"and no answer changes because of it",
                    style=style)
                if shadow.pack:
                    # Truthiness and not `is not None`: a skill may declare
                    # `cognition: {}` — a block that is there and says
                    # nothing — and announcing nought rules would be the
                    # harness reporting work it did not do.
                    console.print(
                        "🧾 rule pack: "
                        + pack_line(shadow.loaded, len(shadow.constraints),
                                    manifest.describe()),
                        style=style)
                elif (manifest is not None and manifest.cognition
                      and not shadow.on):
                    # The pack was validated at the manifest door, so this is
                    # the narrow case the door cannot see — a kernel refusal
                    # against THIS store. Said out loud, because the whole
                    # difference between a shadow with rules and one without
                    # is a frontier, and an empty frontier reads as a finding.
                    console.print(
                        f"🧾 rule pack: NOT loaded, and cognition is off for "
                        f"this run — {REASONING_LOG} says why. The mission "
                        f"runs exactly as it would have",
                        style="yellow")
                else:
                    # THE RESUME. `--resume` reuses the recorded run's id, so
                    # the second process opens the SAME directory, finds the
                    # log and replays it — the pack included, which is why
                    # `open_shadow` does not load one here. `shadow.pack` is
                    # therefore empty on a path where the rules are very much
                    # alive, and reading it would say nothing at the one
                    # moment an operator reconstructing a run needs to be
                    # told the frontier exists. So the count comes off the
                    # STATE, which is where the replayed clauses are.
                    rules = len(shadow.state.rules())
                    goals = len(shadow.state.goals())
                    if rules or goals:
                        console.print(
                            f"🧾 cognition: {rules} rule(s), {goals} goal(s) "
                            f"replayed from the log — this run picks up the "
                            f"pack the process before it loaded, and derives "
                            f"and owes under those clauses. Nothing was "
                            f"loaded again: a second copy would conclude "
                            f"everything twice",
                            style=style)
                if compiling:
                    console.print(
                        "🧠 compiled context: each step's model input "
                        "carries ONE block of what the runtime believes — "
                        "the established facts with the receipt each came "
                        "from, both sides of every open conflict, and what "
                        "is only a model's claim — replacing the block "
                        "before it. It is added to the turn and gates "
                        "nothing: no answer is held, checked or refused "
                        "against it (implies --cognition)",
                        style=style)
                if steering:
                    console.print(
                        "🧭 swarm steering: a STAGED turn's planner is "
                        "offered the independent groups of what is still "
                        "owed — the frontier partitioned by what the "
                        "store's links say is one subject. It is added to "
                        "the planning turn and decides nothing: no child "
                        "is forced per group and no plan is refused for "
                        "ignoring it (implies --cognition)",
                        style=style)
                if graphing:
                    graph_path = run_store.directory(run_id) / GRAPH_LOG
                    console.print(
                        f"🕸  graph context: {graph_path} — this run's links "
                        f"kept as a topology beside the store, and the "
                        f"block gains a RELATED section: what a bounded "
                        f"walk out from the OWED lines is connected to, one "
                        f"edge to a line, with the authority each arrived "
                        f"on. Nothing in it was guessed — the edges are the "
                        f"store's own links — and it is the first section "
                        f"the budget drops. With no goals loaded there is "
                        f"nothing owed to hydrate around and the section is "
                        f"absent (implies --compiled-context)",
                        style=style)
        else:
            console.print(
                f"🧩 cognition: asked for and NOT running — there is no run "
                f"directory to write {REASONING_LOG} into ({RUNS_ENV} is "
                f"off). The mission runs exactly as it would have"
                + (" — and with no store there is no state to compile, so "
                   "--compiled-context adds nothing either" if compiling
                   else "")
                + (" — and no state means no frontier to partition, so "
                   "--swarm-steering adds nothing either" if steering
                   else ""),
                style="yellow")

    def request_tools():
        if native:
            return [*declared, *_function_schemas([RESULT_TOOL]), ANSWER_FUNCTION]
        if getattr(elf.client, "supports_tool_calls", True):
            return declared
        return []

    def chat_fn(messages):
        # The mission loop still reads one JSON object out of the reply; the
        # backend renders any native tool_call back into that shape. So this
        # changes what the SERVER is told, not what the kernel understands.
        extra = dict(sampling)
        if native:
            # THE OTHER PROTOCOL, and it is entirely a property of this
            # request. `tool_choice="required"` is what makes a reply that
            # does not parse and a tool name nobody offers unrepresentable
            # rather than caught; `mission_answer` is declared beside the
            # real tools because under `required` the model has no other
            # way to say it is finished. The store's read tool is picked up
            # from the bus the same way everything else is — it registers
            # itself for the length of the run, so `_function_schemas`
            # returns it while the loop is running and nothing here has to
            # know when.
            extra.update({
                "tools": request_tools(),
                "tool_choice": "required",
                "parallel_tool_calls": True,
            })
        elif declared and getattr(elf.client, "supports_tool_calls", True):
            extra.update({"tools": request_tools(), "tool_choice": "auto"})
        return mission_ask(messages, stream=streaming, **extra)

    def plain_chat_fn(messages, **extra):
        # No tool schemas, deliberately: the swarm's router, planner, gate
        # and synthesizer must answer their question in bare JSON or prose,
        # and a harmony model with a function namespace declared will answer
        # a yes/no question with a tool call.
        #
        # `**extra` is the ONE thing a caller may add, and today that is
        # `response_format` from `SwarmRunner._json_reply`. Sampling is
        # applied after it so a role cannot quietly re-pin a temperature
        # this run's operator chose.
        return plain_ask(messages, stream=False, **extra, **dict(sampling))

    def usage_fn():
        # The side channel beside `chat`. Read straight after each of the
        # two functions above returns, by whichever runner made the call —
        # `chat` returns a string and cannot also return a number without
        # breaking every caller of it. `getattr` with a default because a
        # library caller may hand `Agent` a client that never heard of
        # usage, and a mission must not need one to run.
        return getattr(side, "last_usage", None)

    def tool_calls_fn():
        # The second side channel beside `chat`, read the same way and for
        # the same reason: under the native protocol the decision is not in
        # the string `chat` returns, it is in the provider's `tool_calls`,
        # and `chat` cannot also return a list without breaking every
        # caller of it. Copied out rather than handed over — the backend
        # clears its own on the next call, and the loop is entitled to a
        # list that does not change underneath it.
        return list(getattr(side, "last_tool_calls", []) or [])

    # Read once, here, where a deployment's provider and model are already
    # in hand. There is no price list in this repository and there must not
    # be one — prices move and differ per account — so this is `None` for
    # every deployment that did not write a `pricing:` block, and the
    # ledger then carries tokens and no cost.
    #
    # The provider is read off the CLIENT and not off the agent: the client
    # is the object that made the calls and reported the counts, and it is
    # what the banner above already names. Two readings of "which provider
    # ran" is how a bill gets computed against the wrong price list.
    rate = PricingTable.from_project().rate_for(
        str(getattr(elf.client, "provider", "") or ""), elf.model)

    # Opened BEFORE the connection, so that a harness watching this mission is
    # told about a server it could not reach. A stream that never produces a
    # byte and a mission that failed to start look identical from the far end
    # of a pipe, and only one of them is worth waiting on.
    try:
        sink = open_sink(getattr(args, "events", "") or "")
    except (ValueError, OSError) as exc:
        raise SystemExit(f"--events: {exc}")
    # One switch and one clock for this whole turn, built before the sink's
    # handler is installed because the handler throws the switch.
    #
    # A consumer stopping a turn sends SIGTERM and expects what was already
    # written to survive. Nothing made that true until there was a handler,
    # and the handler alone was not enough: closing the stream ON the signal
    # saved every record except the one that says the run is over. So the
    # first SIGTERM cancels, the loop winds up and writes its own
    # `mission_finished`, the `finally` below closes the sink, and
    # `exit_as_signalled` then makes the exit status the signal's.
    cancel = Cancellation()
    # `None` and not `0` for the steps: this dataclass says unbounded with
    # `None` in every field, and the loop says it with `0` because
    # `mission_started.max_steps` is a required integer on the wire. One
    # translation, here, where the two vocabularies meet.
    budgets = Budgets(max_steps=max_steps or None,
                      max_seconds=getattr(args, "mission_seconds", None))
    deadline = Deadline.of(budgets)
    close_on_sigterm(sink, cancel)
    # The in-turn gate window. Read here so a `None` (flag and env both
    # silent) resolves to the runner's own default in ONE place; `0` is a
    # real value and means "end the turn at the gate, as 0.11 did".
    from core.runtime.control import GATE_WAIT_S
    _gw = getattr(args, "gate_wait", None)
    gate_wait_s = GATE_WAIT_S if _gw is None else max(0.0, float(_gw))

    # The other direction, opened here for the reason the sink is opened
    # before the connection: a platform that handed us a descriptor is
    # entitled to be refused at the door if we cannot read it, rather than
    # to discover minutes later that nothing it sent arrived. It is handed
    # the SAME cancellation the SIGTERM handler holds — `cancel` on the
    # channel and the first signal are one lever reached by two roads —
    # and its cause is `control`, not `sigterm`, so a run stopped this way
    # exits normally instead of dying of a signal nobody sent.
    try:
        control = ControlChannel.open(getattr(args, "control", "") or "",
                                      cancel=cancel)
    except (ValueError, OSError) as exc:
        if sink is not None:
            sink.close()
        raise SystemExit(f"--control: {exc}")
    if control is not None:
        console.print(
            f"🎛  control: {control.spec} — NDJSON commands in: inject, "
            f"cancel, cancel_step, gate_decision. A gate will WAIT here for "
            f"a decision instead of ending the mission",
            style=style,
        )

    try:
        # `nullcontext` and not a fake client: an offline replay has no
        # server, and the honest way to say that is to enter no connection
        # at all rather than to hand the block something shaped like one.
        # Everything inside is unchanged for every other run.
        # One fleet and not one client: the flags are repeatable, so this is
        # N sessions with one lifetime — every server up before the mission
        # starts, every one closed when it ends, and a fleet that cannot
        # bring its third server up stops the two it already opened rather
        # than running a mission on half a plane. With exactly one server
        # named it opens exactly the session `McpClient(transport)` opened,
        # under the same namespace, and prints the same line.
        # The per-call timeout is the platform's to state (--mcp-timeout,
        # env MCP_TIMEOUT_S): the default was measured too short for a
        # broker that stages a governed bundle before returning its handle.
        # The default itself is `mcp_client.DEFAULT_TIMEOUT_S` and not a
        # number retyped here — it is named in the refusal a timed-out
        # handshake raises, and two owners of it would put one number in
        # the message and a different one in the wait.
        _mt = getattr(args, "mcp_timeout", None)
        mcp_timeout = (_mt if _mt is not None and _mt > 0
                       else MCP_DEFAULT_TIMEOUT_S)
        with (nullcontext(None) if not servers
              else McpFleet(servers, bus, timeout=mcp_timeout)) as fleet:
            if local_plane:
                # This package's own tools, and no discovery: they were
                # registered when the agent's `Tools` was built, under the
                # same profile and the same sandbox every other run is
                # governed by. Read off the bus rather than listed here —
                # a second catalogue of what is built in would disagree
                # with the registry the day somebody adds a tool.
                discovered = [str(tool) for tool in bus.list_tools()]
                console.print(
                    f"🧰 {name} is on its BUILT-IN tools — no server was "
                    f"named and this skill's closed set does not need one: "
                    f"{len(discovered)} tool(s) registered: "
                    f"{', '.join(discovered) or '(none)'}",
                    style=style,
                )
            elif not servers:
                discovered = replay.names
                console.print(
                    f"🎞  {name} is offline — the tool plane is "
                    f"{replay.run_id}'s recording: {len(discovered)} tool(s) "
                    f"and {len(replay.dispatches)} recorded dispatch(es). A "
                    f"call the recording does not hold ends the step with a "
                    f"refusal; nothing reaches a server",
                    style=style,
                )
            else:
                # The bridging is the fleet's: one `McpToolBridge` per
                # server, each syncing and following its own server's
                # `tools/list`, all onto this bus. Namespaced `mcp.`,
                # `mcp2.`, … so two planes cannot shadow each other and the
                # audit row names which server ran a call.
                discovered = fleet.discovered
                console.print(
                    f"🔌 {name} connected to {fleet.describe()} — "
                    f"{len(discovered)} tool(s) discovered: "
                    f"{', '.join(discovered) or '(none)'}",
                    style=style,
                )
            tool_names = _mission_tools(manifest, discovered, style, bus)
            # The catalogue is not knowable until the server has answered,
            # so it joins the metadata here rather than at `create`. Through
            # `update_meta` and not by saving a held record: the runner is
            # about to start appending, and writing a whole record back over
            # one it read earlier is precisely the stale-`last_seq` bug
            # `core.durable` was written around.
            if run_store is not None:
                run_store.update_meta(run_id, catalogue=list(tool_names))
            # The plane, written down the moment it is known and read off
            # the bus's own `describe_tool` — the same rendering the
            # catalogue in the system prompt is built from, so a replay
            # rebuilds that prompt from the bytes the recorded run used
            # rather than from whatever this host happens to have
            # registered. The line goes in beside the dispatches because a
            # tool plane is what it offered as well as what it did.
            if recorder is not None:
                recorder.catalogue(bus, tool_names)
            _redeclare(tool_names)
            # What the plane says its tools RETURN, resolved once and here:
            # this is the only moment both halves are in hand — every
            # server has answered `tools/list` and the manifests have
            # composed — and a second place that resolved precedence would
            # be the second answer to which door won.
            #
            # `wire=None` and not `{}` for a run with no server: a built-in
            # plane and an offline replay have nothing to disagree with a
            # manifest's memory, and `{}` would mean a plane that answered
            # with no tools, which is a different fact.
            #
            # Total, like the shadow beside it: declarations steer and
            # never gate, so a resolution that failed costs this run its
            # hints and says so, and the mission is the mission it was.
            #
            # `offered` is the RESOLVED set and not the fleet's: a mission
            # runs bridged tools beside this package's own, and a
            # declaration about a built-in is true. Blaming it on a
            # `tools/list` that was never asked about `fs` would be a false
            # note, on a console, at the top of every run.
            declarations = None
            try:
                declarations = PlaneDeclarations.build(
                    wire=(fleet.output_schemas() if fleet is not None
                          else None),
                    manifest=(manifest.tools if manifest else None),
                    offered=tool_names)
            except Exception as exc:            # noqa: BLE001 - see above
                console.print(
                    f"🏷  declarations: NOT resolved — {scrub(str(exc))}. "
                    f"The mission runs exactly as it would have, with no "
                    f"declarations at all rather than half of them",
                    style="yellow")
            if declarations is not None and (declarations
                                             or declarations.discrepancies):
                console.print(
                    f"🏷  declarations: {declarations.describe()} — what "
                    f"this plane says its tools return, from the servers' "
                    f"`outputSchema` and the skill's `tools:` block. It "
                    f"steers the runtime and reaches no prompt",
                    style=style)
                if declarations.discrepancies:
                    # Never silent, and one line per disagreement: the wire
                    # is the plane speaking now and the manifest is a
                    # memory of it, so a difference means the plane moved
                    # and somebody's file is stale. The wire wins either
                    # way; what this line buys is that a person finds out.
                    #
                    # BOUNDED, for the reason every other rendering in this
                    # package is: one stale envelope key or one renamed
                    # tool can produce a note per tool of a large plane,
                    # and a hundred yellow lines at the top of a run is a
                    # block an operator learns to scroll past — which costs
                    # exactly the finding it was written to deliver. The
                    # count is always exact and the log holds all of them.
                    shown = declarations.discrepancies[:DECLARATION_NOTE_CAP]
                    rest = len(declarations.discrepancies) - len(shown)
                    console.print(
                        f"⚖️  declarations: "
                        f"{len(declarations.discrepancies)} disagreement(s) "
                        f"— the wire wins, and the manifest is a memory of "
                        f"a plane that has changed:\n  - "
                        + "\n  - ".join(note.sentence() for note in shown)
                        + ((f"\n  - … and {rest} more, all of them in "
                            f"{REASONING_LOG}" if shadow is not None
                            else f"\n  - … and {rest} more, which only "
                                 f"--cognition writes down") if rest else ""),
                        style="yellow")
                if shadow is not None:
                    shadow.declare_plane(declarations)
            # The identifier check must not flag the name of a tool this
            # mission offered — the harness wrote that name into the prompt
            # itself. Derived from the resolved set rather than typed into a
            # manifest's `ignore` list, which is how a mission came to spend
            # a repair turn deleting a true sentence about
            # `mcp.catalog_search_assets` while the list carried
            # `catalog.search_assets`. See `GroundingConfig.offering`.
            # `RESULT_TOOL` because `MissionRunner.offered` adds it: the
            # store is on the table too, and the model names it in prose.
            if grounding is not None:
                validator = GroundingValidator.from_config(
                    grounding.offering([*tool_names, RESULT_TOOL]),
                    # The reading tier's reader, used only where a manifest
                    # asked for `reading: true`. `plain_chat_fn` rather than
                    # `chat_fn`, for the reason the swarm's roles use it:
                    # this is one small question answered in bare JSON, and
                    # a harmony model with a function namespace declared
                    # answers a question with a tool call. The mission's own
                    # model, because that is what the reading result was
                    # measured on — see `core.runtime.reading`.
                    ask=lambda prompt: str(plain_chat_fn(
                        [{"role": "user", "content": prompt}]) or ""))
                if deferred_skills is not None:
                    def selected_validator(selected, offered):
                        config = GroundingConfig.from_mapping(selected.grounding)
                        if config is None:
                            return None
                        return GroundingValidator.from_config(
                            config.offering(offered),
                            ask=lambda prompt: str(plain_chat_fn(
                                [{"role": "user", "content": prompt}]) or ""))
                    deferred_skills.validator_factory = selected_validator
            # The second opinion, and the ONE place the manifest's switch
            # for it is read. Off unless a skill wrote `critic: true`, so a
            # deployment that never heard of it builds nothing, reads no
            # config file and emits the stream it always emitted. Said out
            # loud both ways: which model is about to be shown a governed
            # draft is not something an operator should have to infer.
            if grounding is not None and grounding.critic:
                from core.critic.mission import MissionCritic

                critic = MissionCritic()
                if deferred_skills is not None:
                    deferred_skills.critic = critic
                if critic.available:
                    console.print(
                        f"🧐 critic: {critic.provider} — an answer this run "
                        f"cannot ground gets a second opinion, reported "
                        f"beside the grounding verdict and never as it",
                        style=style)
                else:
                    console.print(
                        f"🧐 critic: requested by the skill and UNAVAILABLE "
                        f"— the grounding record will say so rather than "
                        f"pass quietly",
                        style="yellow")
            if manifest:
                # `manifest.composed` is empty for one skill and names all
                # of them, primary first, for several — so the line that
                # says which skill a run is under does not name one of
                # three and leave the other two to be inferred.
                console.print(
                    f"📜 skill {manifest.name}"
                    + (f" + {', '.join(manifest.composed[1:])}"
                       if manifest.composed else "")
                    + f" — {len(tool_names)} tool(s): "
                    + f"{', '.join(tool_names)}"
                    + ("" if validator else "  (no grounding grammar)"),
                    style=style,
                )
            gated = _resolve_gates(getattr(args, "gate_tool", None) or [],
                                   tool_names)
            if ticket is not None:
                # The subtraction has ONE owner — the ticket — and it is
                # applied here as well as inside the runner so that the line
                # an operator reads and the set the loop enforces cannot
                # disagree about what this run gates.
                widened, gated = gated, ticket.widen(gated)
                if len(widened) == len(gated):
                    console.print(
                        f"⚠️  approval {ticket.approval_id} is for "
                        f"{ticket.tool}, which this run does not gate — "
                        f"nothing was widened, and the decision stays unspent",
                        style="yellow")
                else:
                    console.print(
                        f"🔓 approval {ticket.approval_id}: {ticket.tool} was "
                        f"approved by {ticket.decided_by} at "
                        f"{ticket.decided_at} — out of the gated set for THIS "
                        f"run only, and spent the moment it is dispatched",
                        style=style)
            if gated:
                console.print(
                    f"🔒 gated: {', '.join(gated)} — offered and not called; "
                    f"proposing one ends the mission for a person to decide",
                    style=style,
                )
                # Said where it matters and nowhere else: on a mission with no
                # gates there is nothing to record, and a line about approvals
                # on every run would be noise an operator learns to skip.
                if approvals is not None:
                    console.print(
                        f"🗒️  approvals: {approvals.root} — a proposal is "
                        f"written there and answered with --approve <id> "
                        f"--decided-by <who>",
                        style=style)
                else:
                    console.print(
                        f"🗒️  approvals: DISABLED — a gate will stop this "
                        f"mission and leave NO record for anybody to decide "
                        f"against. Unset {APPROVALS_ENV} (or point it at a "
                        f"path) to restore the default",
                        style="yellow")
            if history:
                console.print(
                    f"🧵 history: {len(history)} prior turn(s) seeded as "
                    f"chat messages ahead of the objective",
                    style=style,
                )
            # Built here and injected, rather than reached for inside the
            # loop: a library caller constructing a MissionRunner gets the
            # same bound by passing one, and this function stays the place
            # where a deployment's model, provider and endpoint meet.
            #
            # The client goes in unread: `capabilities` on the local
            # backend is a `GET /models` and the window defers it, so a
            # library caller pays for the probe only if it compacts.
            # Here it is paid immediately and on purpose — the line below
            # is the one place an operator finds out, BEFORE an
            # 11,000-second mission rather than after it, whether the
            # harness knows the endpoint's real window or is running on a
            # declared default. The probe is cached and the same server is
            # about to be asked a question anyway.
            window = MissionWindow(
                provider=getattr(elf, "provider", "") or "",
                model=elf.model,
                client=elf.client,
                request_tools=request_tools,
            )
            console.print(
                f"🪟 context: {window.limit_tokens} input tokens of "
                f"{window.profile.max_context_tokens} "
                f"({window.profile.source}) — older tool round-trips are "
                f"compacted out before the model is asked, and the whole of "
                f"every result stays in the mission store",
                style=style,
            )
            # Both bounds on one line, from the object the run is actually
            # held to, so the console cannot say "8 steps" while the loop
            # runs to 24. "no wall clock" is printed as such rather than
            # omitted: an operator who meant to pass --mission-seconds and
            # mistyped the variable should see that nothing is bounding the
            # waiting, at the top of a run that may last hours.
            console.print(
                f"⏱  ceilings: {budgets.describe()} — neither is set by "
                f"default and this harness imposes no budget of its own; a "
                f"run that hits one you set says which on its last record. "
                f"What stops a run that is going in circles is the "
                f"supervisor, not a count",
                style=style,
            )
            # ONE supervisor for the turn, built here for the reason the
            # window is: this function is where a deployment's model and
            # endpoint meet, and a library caller constructing a runner of
            # its own gets the same behaviour by passing one.
            #
            # `plain_chat_fn` and not `chat_fn`: a review is a question to
            # be answered, and a model handed a function namespace answers a
            # question with a tool call — the failure that function exists
            # to prevent. Through the same recorder and the same replay, so
            # a run with a review in it replays with the review in it.
            supervisor = Supervisor(plain_chat_fn, window=window,
                                    usage_fn=usage_fn)
            console.print(
                f"👁  supervisor: watching for repetition — the same call "
                f"returning the same result {SUP_REPEATS}x, "
                f"{SUP_REJECTIONS} rejected replies running, "
                f"{SUP_STALE} steps with no new evidence, or an A-B-A-B "
                f"oscillation. Each one is put to the model, which says "
                f"progressing, nudge or stuck; at most {SUP_REVIEWS} "
                f"reviews a run, and the last of them cannot say "
                f"progressing",
                style=style,
            )
            # The same word `mission_started` carries on the stream, printed
            # here for the person watching the console. `bwrap` means tool
            # subprocesses run write-isolated with the network denied unless a
            # tool asked and a stripped environment; `none` means no
            # isolation. Either way the in-process MCP tool plane is not
            # sandboxed — it dispatches inside this process and never reaches
            # a child.
            if bus.sandbox_name == "bwrap":
                console.print(
                    "🧱 sandbox: bwrap — tool subprocesses are write-isolated, "
                    "the network is denied unless a tool declares it, and the "
                    "environment is stripped to a small allow-list (MCP tools "
                    "dispatch in-process and are not sandboxed)",
                    style=style,
                )
            else:
                console.print(
                    "🔓 sandbox: none — tool subprocesses run WITHOUT isolation "
                    "(install bubblewrap, or unset JUDAIS_LOBI_SANDBOX/drop "
                    "--unsandboxed, to sandbox them)",
                    style="yellow",
                )
            # The sink is the machine channel and the echo is a person's;
            # both are observers, and neither is the other's client. Built
            # here, once, so the two runners below cannot be given
            # different watchers. With no `--events` and no streaming this
            # is `None` and the loop emits nothing, exactly as before.
            watcher = _watchers(
                sink,
                _ProgressiveAnswer(console, style, name) if streaming
                else None)

            # ── argparse is over; the six objects begin ─────────────────
            #
            # Everything above this line resolved flags, dialled a server
            # and said what it found. Everything below is the library:
            # six builders, one per owner (see `_personality_of` and the
            # five beside it), and then `Run` — the same construction
            # `from judais_lobi import Run` gives a platform, which is
            # what makes this function a CLIENT of the library rather
            # than a second implementation of it.
            # One owner of "is there a bank and where" — `open_bank` reads
            # JUDAIS_LOBI_MEMORY exactly as `open_run_store` reads its
            # variable — and it reuses THIS run's store for the episodic
            # half rather than opening a second one.
            from core.memory.bank import open_bank
            bank = open_bank(skill=(manifest.name if manifest else ""),
                             runs=run_store)
            if bank is not None:
                console.print(
                    f"🧠 memory: {bank.db_path} — principal "
                    f"{bank.principal!r}, {len(bank.blocks())} core "
                    f"block(s), {len(bank.notes())} note(s)",
                    style=style)
            personality = _personality_of(system_message, history, validator,
                                          critic, manifest, memory=bank,
                                          deferred_skills=deferred_skills)
            plane = _plane_of(bus, tool_names, gated, manifest, _redeclare,
                              grants)
            if grants:
                # Said on the console as well as on the opening frame, and
                # said as what it is: an operator widened this run past its
                # profile, which is exactly the line somebody reading a
                # terminal afterwards needs to find.
                console.print(
                    f"🔑 granted for this run: {', '.join(grants)} — beyond "
                    f"profile '{plane.profile or 'none'}'. Scopes only: the "
                    f"sandbox, the gated set and the skill's closed set are "
                    f"unchanged",
                    style="yellow")
            bounds = _bounds_of(max_steps, deadline, cancel, control,
                                gate_wait_s, supervisor)
            store = _store_of(run_store, run_id, recorder, approvals, ticket,
                              shadow, task=task_context)
            # ONE observer for the turn, so the two runners below cannot be
            # given different watchers, and the durable log beside it:
            # emitting is store-first, so the observer holds both.
            observer = _observer_of(store, watcher)
            model = _model_of(
                chat_fn, plain_chat_fn, protocol, window, streaming,
                # Asked of the CLIENT, because the client is the object
                # that knows which backend it is. `getattr` twice: a
                # library caller's client need never have heard of
                # capabilities, and a backend that cannot constrain its
                # decoder is the default.
                bool(getattr(getattr(elf.client, "capabilities", None),
                             "supports_json_mode", False)),
                usage_fn, tool_calls_fn, rate,
                recover_output_budget=getattr(elf.client, "recover_output_budget", None))

            # Which runner continues a recorded run is the RUN's fact and
            # not this command line's — the same rule `--protocol` and the
            # objective are read under. A run that was staged is continued
            # by the staged runner whether or not `--swarm` was typed, and
            # a run that was not is continued by the loop that recorded it
            # even when it was.
            #
            # A CAMPAIGN extends that rule rather than adding a second one:
            # a recorded campaign carries its approved plan in its metadata
            # (`campaign_meta`), and it resumes as a campaign — with its
            # steps' artifacts and its steps' scopes — because a staged
            # runner picking it up would re-run the remaining steps holding
            # neither. The plan is read off the record and not off whatever
            # `--campaign-plan` names now, since the plan is immutable once
            # approved.
            campaign_plan = None
            if recorded is not None:
                campaign_plan = resumed_campaign(recorded.meta.meta)
            elif planned is not None:
                campaign_plan = planned
            elif getattr(args, "campaign", False):
                console.print(
                    "🗂  campaign: drafting a plan of missions — it is shown "
                    "for approval before any of it runs",
                    style=style)
                campaign_plan = _drafted_campaign(objective, model, manifest)
            staged_resume = recorded is not None and recorded.staged
            if (getattr(args, "swarm", False) and recorded is not None
                    and not staged_resume):
                # A resume continues the loop that was recorded, and what
                # was recorded is a MissionRunner's: the swarm's own
                # records are its sub-missions' renumbered into one stream.
                # Re-triaging and re-planning would be a different mission
                # under the same run id, so `--swarm` is set aside for this
                # turn and said out loud rather than silently honoured.
                console.print(
                    "🐝 swarm: set aside for this turn — --resume continues "
                    "the recorded loop, and re-triaging would be a different "
                    "mission under the same run id",
                    style="yellow",
                )
            if campaign_plan is not None:
                # A campaign is a `SwarmRunner` whose plan a person wrote
                # and approved rather than one a planner drew, so it is
                # built here beside the staged turn and out of the same
                # `Run`. `--swarm` beside it is not honoured and is not
                # silently dropped: a plan of missions IS the staging.
                if getattr(args, "swarm", False):
                    console.print(
                        "🐝 swarm: set aside — a campaign is already a plan "
                        "of missions, and triaging one would replace the "
                        "plan somebody approved",
                        style="yellow")
                templates, campaign_packs = _campaign_packs(args, personality)
                console.print(
                    f"🗂  campaign {campaign_plan.campaign_id}: "
                    f"{len(campaign_plan.steps)} step(s), "
                    f"{'auto-approved' if args.auto_approve else 'needs approval'}"
                    f" — each step is a child run with its own scopes, and "
                    f"artifacts hand off between them",
                    style=style)
                try:
                    runner = CampaignRunner(
                        Run(personality, plane, bounds, store, observer,
                            model),
                        campaign_plan,
                        templates=templates, packs=campaign_packs,
                        # Serial. `CampaignRunner` takes `parallel=`
                        # and a library caller may pass it; nothing on this
                        # command line sets it, exactly as nothing sets the
                        # swarm's.
                        parallel=1,
                        auto_approve=bool(args.auto_approve),
                        interactive=_at_a_terminal())
                except CampaignRefused as exc:
                    raise SystemExit(f"--campaign: {exc}")
            elif staged_resume or (getattr(args, "swarm", False)
                                   and recorded is None):
                from core.runtime.swarm import SwarmRunner
                if not staged_resume:
                    console.print(
                        "🐝 swarm: triage first; small questions run direct, "
                        "complex ones are planned, executed in small steps, "
                        "gated and synthesized — same model throughout",
                        style=style,
                    )
                # The six, staged. `from_run` is the door for a caller
                # that already has a `Run` — which this function now is —
                # and it adopts that run whole: one plane, one clock, one
                # supervisor, one observer and one ledger for the turn,
                # branched per stage rather than rebuilt per stage.
                #
                # `plain_chat_fn`, `json_mode` and the manifest's
                # `sdk_import` are not parameters here any more: they are
                # fields of `Model` and `Personality`, which is where the
                # staged path already reads them from.
                runner = SwarmRunner.from_run(
                    Run(personality, plane, bounds, store, observer, model))
            else:
                # The library API, called by the CLI, with nothing in
                # between: `Run(personality, plane, bounds, store,
                # observer, model)` is the same line `PLATFORMS.md` tells
                # a platform to write. `MissionRunner` is still the
                # adapter for a caller holding thirty facts instead of
                # six — `tests/test_mission.py` is its conformance suite —
                # and this function is no longer such a caller.
                runner = Run(personality, plane, bounds, store, observer,
                             model)
            # AFTER the runner exists, because the replay renders a
            # recorded tool result through the runner's own
            # `_render_result` rather than a second copy of it — one owner
            # of what a result reads like in the conversation, so the
            # resumed model does not read a differently-worded transcript
            # of its own previous turns.
            resumption = None
            if recorded is not None:
                resumption = rebuild(runner, recorded)
                console.print(
                    f"⏩ replayed: {resumption.steps_replayed} step(s), "
                    f"{len(resumption.store.results)} stored result(s), "
                    f"continuing at index {resumption.next_index}",
                    style=style,
                )
                for sentence in resumption.lost:
                    console.print(f"   ⚠️  not replayed: {sentence}",
                                  style="yellow")
            # Passed only when there is one, and both runners take it: a
            # direct resume hands a `Resumption` to a `MissionRunner` and a
            # staged one hands a `StagedResumption` to a `SwarmRunner`, and
            # which of the two was built was decided above off the record.
            try:
                transcript = (runner.run(objective) if resumption is None
                              else runner.run(objective, resumption))
            except ReplayExhausted as exc:
                # The loop asked for a turn the recording does not have —
                # a repair turn a stricter grammar bought itself, most
                # likely. `mission_finished` has already gone out from the
                # runner's own `finally`, so the stream is closed and the
                # new run directory is complete as far as it goes; what is
                # owed is the sentence saying which call ran off the end.
                raise SystemExit(f"--replay: {exc}")
            finally:
                target = getattr(args, "task_state_out", None)
                if target is not None and task_context is not None:
                    try:
                        import json
                        from core.durable import atomic_write_text
                        pointer = task_context.export_handoff().as_record()
                        atomic_write_text(target, json.dumps(pointer, ensure_ascii=False))
                    except (OSError, ValueError, TypeError):
                        console.print("Task handoff export unavailable; no replacement action was run.", style="yellow")
    except (McpUnavailable, McpConnectionError) as exc:
        # Scrubbed like everything else a mission says about a failure: this
        # message names the transport, and a transport is a URL, a socket path
        # or a command line on this host.
        #
        # And a NON-ZERO status, which is the `silence` clause of
        # EXIT_CONTRACT read the only way it can be honoured: a server that
        # was never reached is a mission that emitted zero events, the clause
        # says such a run has FAILED and a consumer must report it as one,
        # and a consumer that spawned us reads the exit status. Returning 0
        # here told it the turn finished, with an empty stream and prose on a
        # channel it is told not to parse — the exact shape of a pane that
        # renders a blank reply. The sentence goes to stderr, where the
        # `diagnostic` clause says a consumer looks when there were no
        # events; the console line above is the same fact for the person
        # reading a terminal, which is the two-channel split the contract
        # asks for and not a message printed twice by accident.
        console.print(f"❌ {scrub(str(exc))}", style="red")
        raise SystemExit(scrub(str(exc)))
    finally:
        # In the `finally` for the reason `mission_finished` is: a replay
        # that ended badly is exactly the one whose divergence somebody
        # needs to read. `drift.first` is `None` on a clean replay, which
        # is a positive statement — the run asked the recording's own
        # questions all the way through — and not the absence of a field.
        if replay is not None and run_store is not None and run_id:
            run_store.update_meta(run_id, drift=replay_model.as_record())
        if sink is not None:
            sink.close()
        # And the claim, in the same `finally` and for the same reason the
        # descriptor is: a run that ended badly is exactly the run whose
        # lock somebody else needs released so they can reconcile it. The
        # process exit would do it anyway; this makes the moment explicit
        # and stops the heartbeat thread touching a finished run.
        if run_hold is not None:
            run_hold.release()
        # In the same `finally` and for the same reason: the descriptor
        # belongs to whoever spawned us, and a run that ended badly is
        # exactly the one that must still let go of it. The reader is a
        # daemon thread and may be blocked on a pipe nobody will write to
        # again; it is not waited on.
        if control is not None:
            control.close()
        # In the `finally` for the same reason `mission_finished` is: a run
        # that ended badly is exactly the run whose audit gaps matter. The
        # bus already said the FIRST failure on stderr with its exception;
        # this is the count, and it is the line an operator sees whether the
        # mission answered, was killed, or never reached a server.
        failures = getattr(bus, "audit_failures", 0)
        if failures:
            console.print(
                f"⚠️  audit: {failures} entr{'y' if failures == 1 else 'ies'} "
                f"could NOT be written (see stderr) — this run is not fully "
                f"recorded",
                style="red",
            )

    for step in transcript.steps:
        # A turn's calls, and a JSON-protocol turn IS its call — so the
        # step stands in for a one-element list of itself and the two
        # protocols print through one loop. `step.calls` is empty on every
        # JSON run, which is why this line changes nothing about what an
        # operator has always seen; a native turn that dispatched three
        # tools prints three lines instead of hiding two of them.
        for call in step.calls or ([step] if step.tool else []):
            mark = "⚠️" if call.refused else "🔧"
            cut = f" [truncated → {call.handle}]" if call.truncated else ""
            console.print(f"{mark} {call.tool}({call.arguments}){cut}",
                          style=style)
            if call is not step and call.error:
                console.print(f"   {scrub(call.error)}", style="yellow")
        if step.error:
            console.print(f"   {scrub(step.error)}", style="yellow")

    if (isinstance(runner, CampaignRunner)
            and transcript.outcome != AWAITING_APPROVAL):
        # A campaign's product is FILES, and the answer is prose about
        # them. An operator who ran one and got only the prose has to go
        # looking for what it actually left behind, which for a plan of
        # missions is the thing they wanted. Not on a plan that stopped for
        # approval: nothing ran, and a list of empty directories would be
        # noise over the sentence that says what to do next.
        console.print(f"🗂  campaign artifacts under {runner.campaign_dir}:",
                      style=style)
        for entry in campaign_plan.steps:
            left = runner.artifacts_of(entry.step_id)
            console.print(f"   {entry.step_id}: "
                          + (", ".join(left) if left else "(nothing)"),
                          style=style)

    report = transcript.grounding
    if report is not None and report.ran:
        # Three words, not two. "grounded" over an answer that cited nothing
        # is what six of the first ten measured missions printed, and it read
        # exactly like the line over an answer that cited three things right.
        if not report.grounded:
            state = "UNGROUNDED"
        elif not report.verified:
            state = "NOTHING CHECKED"
        else:
            state = "grounded"
        console.print(
            f"🔎 {state}: "
            + "; ".join(f"{r.check} — {r.detail}" for r in report.results
                        if r.configured),
            style=style if report.verified else "yellow",
        )

    if transcript.completed:
        # Before the answer, like the grounding verdict above it: an answer a
        # run was asked for because it had stopped getting anywhere is still
        # the answer, and a reader deciding how much to lean on it wants to
        # know that before they read it rather than after.
        if transcript.reason == STUCK:
            console.print(
                f"👁  The supervisor judged this run stuck after "
                f"{len(transcript.steps)} step(s) — it was going round "
                f"rather than getting anywhere — and asked for the best "
                f"answer it could write from what it had. Nothing ran out: "
                f"read what follows as partial.",
                style="yellow")
        # The same text the stream carried on `answer`, scrubbed the same way,
        # so the console and the record a pane renders say the same thing.
        console.print(Markdown(f"🧞 **{name}:** {scrub(transcript.answer)}"),
                      style=style)
    elif transcript.outcome == AWAITING_APPROVAL:
        # Distinguished from every other unfinished outcome, because it is the
        # only one where the right next move belongs to a person rather than
        # to the operator: nothing failed, and nothing was called.
        proposed = transcript.awaiting or {}
        console.print(
            f"⏸️  Waiting on a person: {name} proposed "
            f"{proposed.get('tool', '?')}({proposed.get('arguments', {})}) "
            f"and it was NOT called.",
            style="yellow",
        )
        # The id and the exact next command. A gate that told somebody they
        # had to decide, and not how, is a gate that gets answered by
        # deleting the flag.
        recorded = proposed.get("approval_id") or ""
        if recorded:
            console.print(
                f"   approval {recorded} — decide it with:\n"
                f"     --mission --approve {recorded} --decided-by <who> "
                f"[--note '<why>']\n"
                f"     --mission --refuse {recorded} --decided-by <who>\n"
                f"   then resume with:  --mission --approval {recorded} "
                f"'<the objective>'",
                style="cyan")
        else:
            console.print(
                "   No durable record was written, so there is no id to "
                "decide against. See the reason above.",
                style="red")
    elif transcript.reason == CANCELLED:
        # Not a failure, and it must not read like one. Somebody asked, and
        # the run wound up rather than being killed between records — which
        # is why there is a transcript above this line to read at all.
        console.print(
            f"🛑 Mission cancelled after {len(transcript.steps)} step(s). "
            f"It wound up on request: the transcript above is complete as far "
            f"as it goes, and the stream closed itself.",
            style="yellow",
        )
    elif transcript.budget is not None:
        # WHICH budget, with the numbers. "budget_exhausted" alone sent an
        # operator to lengthen a step cap that was not the thing that ran out.
        spent = transcript.budget
        console.print(
            f"⏹️  Mission ran out of {spent.which}: {spent.spent} of "
            f"{spent.limit}. Nothing failed — the run hit a bound you set.",
            style="yellow",
        )
    elif transcript.reason == STUCK:
        # Not a budget and not a failure of the plane: the run was repeating
        # itself, was asked for its best answer, and had none to give.
        console.print(
            f"👁  The supervisor judged this run stuck after "
            f"{len(transcript.steps)} step(s) and wound it up. It was asked "
            f"for its best answer with what it had and did not write one; "
            f"nothing ran out and no ceiling was reached.",
            style="yellow",
        )
    else:
        console.print(
            f"⏹️  Mission ended without an answer: {transcript.outcome}",
            style="yellow",
        )
    # Last, after everything a person or a consumer reads: a run that was
    # SIGTERM'd has now done all of a clean exit's work and owes only the
    # exit status, which must still be the signal's.
    exit_as_signalled(cancel)

    # Last, and only when a provider actually reported: an empty line here
    # would be a run claiming to have spent nothing, and "nothing reported"
    # is not "nothing spent". Rendered by the ledger itself so the console
    # and `mission_finished.usage` cannot disagree about the arithmetic.
    spent = transcript.usage.console_line(rate)
    if spent:
        console.print(spent, style=style)


#: The distribution this CLI is part of — the name ``pip show`` answers to
#: and the name :mod:`importlib.metadata` is asked for.  One string,
#: because a second spelling of it is a ``--version`` that reports nothing
#: on a machine where the package is installed under the other one.
DISTRIBUTION = "judais-lobi"

#: What :func:`installed_version` says when the metadata is not there.
#: An honest sentence and never a number: an uninstalled checkout has a
#: ``setup.py`` sitting right next to it, and reading a version out of the
#: source tree would answer "what does this source say" to an operator who
#: asked "what is deployed here" — which are different questions on every
#: machine where a checkout shadows an install.
UNINSTALLED = f"{DISTRIBUTION} (uninstalled checkout)"


def installed_version() -> str:
    """The version of the installed distribution, as one line.

    Asked of :mod:`importlib.metadata`, which reads the metadata that was
    written when the package was installed — the same answer ``pip show``
    gives, because it is the same source.  That is the whole point of the
    flag: an operator looking at a deployed host has to be able to ask the
    binary what it is, and until now the only way was to ask pip about a
    name and hope the thing on ``PATH`` came from it.

    :data:`UNINSTALLED` when there is no metadata to read, which is a
    checkout being run in place.  Never a guess: a version is either what
    the installer recorded or it is absent, and the same rule governs
    :class:`core.runtime.backends.base.Usage` for the same reason — a
    number nobody recorded, printed as though somebody had, is worse than
    the absence it is standing in for.
    """
    from importlib.metadata import PackageNotFoundError, version

    try:
        return f"{DISTRIBUTION} {version(DISTRIBUTION)}"
    except PackageNotFoundError:
        return UNINSTALLED


def _main(AgentClass):
    # The two words `--replay-tools` takes, off the module that owns them
    # rather than typed here: a second spelling of "recorded" is a flag
    # that accepts a value nothing serves. Imported inside the function
    # because argparse needs the value at `add_argument` time and this
    # module's header stays light on purpose.
    from core.runtime.replay import (
        REPLAY_TOOLS as REPLAY_TOOL_PLANES, TOOLS_RECORDED as REPLAY_RECORDED,
    )
    # Same reason, same idiom: the number `--mcp-timeout`'s help quotes is
    # the one the client actually waits and the one its timeout refusal
    # names, not a third copy of it typed into a sentence.
    from core.tools.mcp_client import DEFAULT_TIMEOUT_S as MCP_DEFAULT_TIMEOUT_S

    parser = argparse.ArgumentParser(description=f"{AgentClass.__name__} CLI Interface")
    # Optional at the parser and checked below `parse_args`: it is required
    # for every entry point EXCEPT `--mission --resume` (the recorded run
    # already holds the objective) and `--approve`/`--refuse` (which answer a
    # gate and exit). argparse cannot express "required unless", and a
    # positional it thinks is optional with a refusal that names the
    # exception is a better error than a usage block.
    parser.add_argument("message", type=str, nargs="?", default=None,
                        help="Your message to the AI. Omit it only with "
                             "--mission --resume, --approve or --refuse")
    # Answered before anything else is read — see below `parse_args`. Not
    # argparse's own `action="version"`: that one builds its string at
    # `add_argument` time, so every chat turn and every mission on this
    # entry point would pay a metadata lookup to print a line nobody asked
    # for.
    parser.add_argument("--capture", default="", metavar="fd:N",
                        help="an inherited Unix socket the host records this mission over: every "
                             "model request, reply and tool call, beside the work and never in "
                             "front of it; a channel that fails costs the recording only. "
                             "Mission only")
    parser.add_argument("--capture-root", default="", metavar="DIRECTORY",
                        help="keep the mission's own files in this host-governed directory, each "
                             "masked by the host before it is written; with --capture and "
                             "--capture-until")
    parser.add_argument("--capture-until", default="", metavar="UTC",
                        help="when the files under --capture-root expire; with it")
    parser.add_argument("--version", action="store_true",
                        help="print the installed judais-lobi version and "
                             "exit; says so plainly when this is an "
                             "uninstalled checkout rather than guessing")
    parser.add_argument("--empty", action="store_true", help="Start new conversation")
    parser.add_argument("--purge", action="store_true", help="Purge long-term memory")
    parser.add_argument("--secret", action="store_true", help="Do not save this message")

    parser.add_argument("--model", type=str, help="Model to use")
    parser.add_argument("--provider", type=str, choices=list(PROVIDERS),
                        help="Force provider backend. 'openai' and "
                             "'mistral' fall back to each other when a key "
                             "is missing; 'anthropic' (ANTHROPIC_API_KEY, "
                             "needs the [anthropic] extra) and 'local' do "
                             "not — 'local' is an OpenAI-compatible "
                             "endpoint at LOCAL_API_BASE serving "
                             "LOCAL_MODEL")
    parser.add_argument("--profile", type=str,
                        choices=[m.value for m in ProfileMode],
                        default=None,
                        help="Capability profile: deny-by-default is 'safe' "
                             "(read fs/git, run verifiers, call a connected "
                             "MCP server). 'dev' adds write + shell/python "
                             "exec, 'ops' adds deploy/network, 'god' is "
                             "wildcard. Unset falls back to JUDAIS_LOBI_PROFILE "
                             "then 'safe'; a flag beats the env var "
                             "(env: JUDAIS_LOBI_PROFILE)")
    parser.add_argument("--grant", action="append", default=None,
                        metavar="SCOPE[,SCOPE...]",
                        help="Pre-authorise capability scopes for THIS run, "
                             "beyond whatever --profile grants. Comma-"
                             "separated and repeatable: --grant http.read "
                             "lets a mission under 'safe' fetch a page "
                             "without opting the whole run up to 'ops'. It "
                             "widens SCOPES only — the sandbox, the gated "
                             "set and the skill's closed set are unchanged, "
                             "and a campaign step narrower than the grant is "
                             "still refused. '*' is not a grant; that is "
                             "--profile god. The scopes ride the opening "
                             "frame as `granted`")
    # Both published names, in the published order — see
    # `_personality_default` and `TAI_PERSONALITY_ENV` below.
    parser.add_argument("--personality", type=Path,
                        default=_personality_default(),
                        help="Load a PersonalityConfig from a TOML/JSON/YAML "
                             "file instead of the built-in one "
                             "(env: TAI_PERSONALITY, then ELF_PERSONALITY)")

    # mission mode: the model picks the tool, from a server's tools/list
    parser.add_argument("--mission", action="store_true",
                        help="Run a mission: discover tools over MCP and let "
                             "the model choose them")
    # Repeatable, and the environment forms are read in
    # `core.tools.mcp_client.transports_from_args` rather than as a `default=`
    # here: argparse APPENDS to an `append` action's default, so an operator
    # with MCP_STDIO set who also passed --mcp-stdio would silently bridge two
    # servers, one of them a plane they had forgotten was in their shell.
    parser.add_argument("--mcp-stdio", type=str, action="append", default=None,
                        metavar="[NAME=]COMMAND",
                        help="MCP server to spawn over stdio, as a command line "
                             "(env: MCP_STDIO). Repeatable: the first server's "
                             "tools are namespaced `mcp.`, the next `mcp2.`, or "
                             "write NAME= to choose")
    parser.add_argument("--mcp-url", type=str, action="append", default=None,
                        metavar="[NAME=]URL",
                        help="MCP server to reach over streamable HTTP "
                             "(env: MCP_URL). Repeatable and namespaced like "
                             "--mcp-stdio")
    parser.add_argument("--mcp-token", type=str, action="append", default=None,
                        help="Bearer token for --mcp-url (env: MCP_TOKEN), "
                             "paired with the --mcp-url given in the SAME "
                             "position — a token is one server's credential. "
                             "Prefer the env var; an argument is visible in ps")
    parser.add_argument("--mcp-timeout", type=float,
                        default=_env_mcp_timeout(),
                        metavar="SECONDS",
                        help=f"Per-call timeout for MCP tool calls, in "
                             f"seconds. A property of the platform holding "
                             f"the other end, like --gate-wait: a broker "
                             f"that stages a large bundle before returning "
                             f"a handle legitimately takes longer than the "
                             f"default {MCP_DEFAULT_TIMEOUT_S:g}. "
                             f"Non-positive values mean the "
                             f"default (env: MCP_TIMEOUT_S)"),
    parser.add_argument("--mission-steps", type=int, default=None,
                        help="Hard ceiling on model turns in a mission. "
                             "UNSET MEANS NO CEILING, like --mission-seconds: "
                             "this harness imposes no step budget of its own, "
                             "because how many turns a question is worth is "
                             "not a thing it can know. A run that goes in "
                             "circles is caught by the supervisor instead — "
                             "it watches for repetition, asks the model what "
                             "the pattern means, and nudges or winds the run "
                             "up. Set this when you want a hard stop anyway; "
                             "with --resume it is read as that many FURTHER "
                             "steps, and unset the resumed run keeps whatever "
                             "the run was started with")
    parser.add_argument("--resume", type=str,
                        default=os.getenv("MISSION_RESUME", ""),
                        metavar="RUN_ID",
                        help="Carry on a recorded mission: the run id printed "
                             "when it started, which also rides the opening "
                             "frame as mission_started.run_id. The objective "
                             "comes off that run's own record, so the message "
                             "may be omitted; passing one that is not the "
                             "recorded objective is refused. A run that "
                             "already finished is refused too — except one "
                             "that ended awaiting_approval, which is waiting "
                             "on a person rather than on this harness "
                             "(env: MISSION_RESUME)")
    parser.add_argument("--replay", type=str,
                        default=os.getenv("MISSION_REPLAY", ""),
                        metavar="RUN_ID",
                        help="Run a recorded mission AGAIN, from its "
                             "recording: the model's replies come out of that "
                             "run's model.jsonl in order and, unless "
                             "--replay-tools live, its tool results come out "
                             "of tools.jsonl — so no server is dialled and no "
                             "model is asked. The objective comes off the "
                             "record, so the message may be omitted. The "
                             "replayed run is a NEW run directory whose "
                             "meta.json carries replay_of and any drift, and "
                             "grounding runs fresh over the recorded answer, "
                             "which is how a grounding change is scored on "
                             "yesterday's runs. Not --resume: that continues "
                             "an unfinished run against a live model "
                             "(env: MISSION_REPLAY)")
    parser.add_argument("--replay-tools", type=str, default=REPLAY_RECORDED,
                        choices=list(REPLAY_TOOL_PLANES),
                        metavar="recorded|live",
                        help="Where a replayed run's tool results come from. "
                             "'recorded' (the default) serves them out of the "
                             "recording, which is what makes a replay need no "
                             "server; a call the recording does not hold ends "
                             "the step with a refusal rather than reaching "
                             "one. 'live' dispatches against the real plane "
                             "and needs --mcp-url/--mcp-stdio, for the "
                             "experiment where the tools are what changed")
    parser.add_argument("--mission-seconds", type=float,
                        default=_env_seconds("MISSION_SECONDS"),
                        help="Wall-clock budget for a mission, in seconds. "
                             "UNSET MEANS UNBOUNDED, and that is deliberate: "
                             "steps bound the work, seconds bound the "
                             "waiting, and a default nobody chose would kill "
                             "a slow local model mid-answer. Checked between "
                             "steps and before each model call, and shared by "
                             "every stage of a --swarm turn — one clock for "
                             "the mission, not one per sub-mission. A model "
                             "call already in flight is not interrupted, so "
                             "the real bound is this plus one round trip "
                             "(env: MISSION_SECONDS)")
    parser.add_argument("--cognition", action="store_true",
                        default=bool((os.getenv("JUDAIS_LOBI_COGNITION")
                                      or "").strip()),
                        help="Carry a shadow cognitive state through this "
                             "mission: every tool receipt is harvested into "
                             "propositions with the receipt as their "
                             "evidence, and the whole log of it is written "
                             "as reasoning.jsonl beside the run's "
                             "events.jsonl. SHADOW means it never decides: "
                             "no gate, no answer held, checked or refused "
                             "against it, and with it off the run is byte "
                             "for byte the run it always was. One thing "
                             "reads it back, and only where the run has "
                             "GOALS loaded (a rule pack): at each step "
                             "boundary the supervisor is handed what the "
                             "run believes, and a frontier that has not "
                             "moved for five steps may spend one advisory "
                             "review turn the run would not otherwise have "
                             "spent. That review can nudge and it can never "
                             "end the mission. No goals, no signal, and "
                             "--compiled-context is the flag that puts any "
                             "of this in front of the model. It is not free "
                             "of TIME, though: "
                             "the harvest and one fsync run inside the step, "
                             "about 6 ms a step here, so a mission budgeted "
                             "tight with --mission-seconds may notice. Needs "
                             "a run directory: with JUDAIS_LOBI_RUNS off "
                             "there is nowhere to write it and the flag says "
                             "so (env: JUDAIS_LOBI_COGNITION)")
    parser.add_argument("--compiled-context", action="store_true",
                        default=bool((os.getenv(
                            "JUDAIS_LOBI_COMPILED_CONTEXT") or "").strip()),
                        help="Put the runtime's view of the problem into "
                             "each step's model input: ONE block, replacing "
                             "the block the step before it had, holding the "
                             "established facts with the receipt handle each "
                             "came from, both sides of every open conflict, "
                             "what the goals still require (OWED — the "
                             "ranked frontier, cheapest first, naming the "
                             "goal each line serves), and what is only a "
                             "model's claim — each graded "
                             "verified / sourced / model-extracted / "
                             "speculative, and a line the store CONCLUDED "
                             "rather than read marked `derived` because no "
                             "receipt stands behind it. It rides last, next to the "
                             "current turn, and the cached prefix (persona, "
                             "protocol, catalogue, conduct) does not move "
                             "for it. Bounded to 4,000 characters, and what "
                             "does not fit is named rather than dropped in "
                             "silence, pointing at the mission's result "
                             "store, which holds every receipt whole under "
                             "the handle the fact lines print. This IMPLIES "
                             "--cognition and turns "
                             "it on rather than refusing, because the view "
                             "is compiled from that state. It gates nothing: "
                             "no answer is held, checked or refused against "
                             "it, and a compiler that fails leaves the "
                             "mission exactly as it was (env: "
                             "JUDAIS_LOBI_COMPILED_CONTEXT)")
    parser.add_argument("--swarm-steering", action="store_true",
                        default=bool((os.getenv(
                            "JUDAIS_LOBI_SWARM_STEERING") or "").strip()),
                        help="Offer a STAGED turn's planner the independent "
                             "groups of what this run still owes: the "
                             "frontier partitioned by what the store's own "
                             "links say is the same subject, so obligations "
                             "sharing no subject fall in different groups. "
                             "The planner reads them and plans; the frontier "
                             "informs and never decides. No child is forced "
                             "per group, no plan is refused for ignoring it, "
                             "nothing reaches the supervisor, and a turn "
                             "that is not staged — or whose frontier has "
                             "fewer than two independent groups — sends the "
                             "prompt it would have sent with this off, byte "
                             "for byte. One bounded block per planning "
                             "round, replacing nothing because a round "
                             "builds its prompt fresh; capped at 4 groups "
                             "and 3 owed lines each, with both overflows "
                             "named. This IMPLIES --cognition and turns it "
                             "on rather than refusing, because the groups "
                             "are computed from that state; a hint that "
                             "fails stops for the run, writes one note and "
                             "leaves the mission exactly as it was (env: "
                             "JUDAIS_LOBI_SWARM_STEERING)")
    parser.add_argument("--graph-context", action="store_true",
                        default=bool((os.getenv(
                            "JUDAIS_LOBI_GRAPH_CONTEXT") or "").strip()),
                        help="Keep this run's links as a TOPOLOGY beside the "
                             "store — written as graph.jsonl in the run "
                             "directory, with its own versions — and add one "
                             "RELATED section to the compiled block: the "
                             "entities a bounded walk out from the OWED "
                             "lines reaches, one edge to a line, each "
                             "naming the relation and the authority it "
                             "arrived on. Nothing in it is guessed: an edge "
                             "is one of the store's own links, carrying that "
                             "link's evidence, so no model proposal and no "
                             "value coincidence can enter. It is a reason to "
                             "look and never a finding, which is why it is "
                             "the FIRST section the budget drops. With no "
                             "goals loaded nothing is owed, so there is "
                             "nothing to hydrate around and the section is "
                             "simply absent. This IMPLIES "
                             "--compiled-context (and through it "
                             "--cognition) and turns them on rather than "
                             "refusing, because RELATED is a section of that "
                             "block. It gates nothing, and a graph that "
                             "fails costs the section and leaves the "
                             "harvest, the block and the mission exactly as "
                             "they were (env: JUDAIS_LOBI_GRAPH_CONTEXT)")
    parser.add_argument("--no-grounding", action="store_true",
                        default=bool((os.getenv("MISSION_NO_GROUNDING")
                                      or "").strip()),
                        help="Do not check this run's answers, and do not "
                             "ask a critic about them. The skill's "
                             "`grounding:` block is still PARSED — an "
                             "unusable one still refuses at the door — and "
                             "nothing is built from it: no validator, no "
                             "critic, no repair turn, no caveat, and no "
                             "`grounding` record on the stream. For a "
                             "CONVERSATIONAL surface, where a figure comes "
                             "from the tool catalogue rather than a tool "
                             "result and a repair turn rewrites a correct "
                             "answer into a compliance report. Leave it off "
                             "wherever answers are governed findings "
                             "(env: MISSION_NO_GROUNDING)")
    parser.add_argument("--swarm", action="store_true",
                        default=bool((os.getenv("MISSION_SWARM") or "").strip()),
                        help="Stage the mission when it needs staging: a "
                             "cheap triage call routes small questions "
                             "straight to the ordinary mission loop and "
                             "complex ones through plan / execute / gate / "
                             "synthesize — small specialized prompts over "
                             "the SAME model and the SAME tool bus. The "
                             "events vocabulary and the step cap are "
                             "unchanged (env: MISSION_SWARM)")
    parser.add_argument("--history", type=Path,
                        default=_env_path("MISSION_HISTORY"),
                        help="JSON file of prior conversation turns — an "
                             "array of {role: user|assistant, content} "
                             "objects, oldest first — seeded into the model's "
                             "message list as real chat turns ahead of the "
                             "objective. A chat-tuned model attends to "
                             "role-tagged turns and ignores the same turns "
                             "pasted into the objective as text, so a caller "
                             "passing this must NOT also fold the history "
                             "into the message. A file, not an argument: a "
                             "conversation is many KB and argv is visible in "
                             "ps (env: MISSION_HISTORY)")
    parser.add_argument("--no-task-state", action="store_true",
                        help="Disable default run-local task/reference tracking; preserves legacy behavior")
    parser.add_argument("--task-owner", default="",
                        help="Caller-supplied owner binding for private state; not authentication")
    parser.add_argument("--task-thread", default="",
                        help="Caller-supplied thread binding for private state")
    parser.add_argument("--task-state-in", type=Path,
                        help="Private scoped handoff pointer, never conversation JSON")
    parser.add_argument("--task-state-out", type=Path,
                        help="Write a private scoped handoff pointer after this turn")
    # Unset means UNSENT, not zero. See the note beside `chat_fn`: the default
    # is the server's own, deliberately, because a noise floor taken at a
    # temperature nobody ships is not a floor.
    parser.add_argument("--temperature", type=float, default=None,
                        help="Sampling temperature for a mission. Unset sends "
                             "none and the server's default applies — which "
                             "is what the product runs at, so a measurement "
                             "of the deployed agent leaves this alone")
    parser.add_argument("--top-p", type=float, default=None,
                        help="Nucleus sampling for a mission. Unset sends none")
    parser.add_argument("--seed", type=int, default=None,
                        help="Sampling seed for a mission, where the server "
                             "honours one. Unset sends none. NOT a determinism "
                             "guarantee: a batching server can still vary")
    # Default "" and not "json", deliberately: `--resume` has to be able to
    # tell "nobody said" from "somebody said json". See `_mission_protocol`.
    parser.add_argument("--protocol", type=str,
                        default=os.getenv("MISSION_PROTOCOL", ""),
                        metavar="json|native",
                        help="How the model is asked to decide. 'json' (the "
                             "default) is one JSON object per reply, parsed "
                             "here. 'native' declares the mission's tools as "
                             "functions, declares a mission_answer function "
                             "beside them, and asks the server for "
                             "tool_choice=required — so a reply that does not "
                             "parse and a tool name nobody offers become "
                             "unrepresentable rather than caught, and one "
                             "turn may call several tools. Refused at the "
                             "door on a backend that does not declare "
                             "supports_tool_calls and "
                             "supports_tool_choice_required. Off by default "
                             "until the eval harness has scored it "
                             "(env: MISSION_PROTOCOL)")
    # The variable is the flag's default, so the flag still wins — the same
    # arrangement every other pair on this surface has. Named for the thing
    # it turns OFF, because streaming is the default and a `--stream` flag
    # nobody needs to pass is a flag nobody reads.
    parser.add_argument("--no-stream", action="store_true",
                        default=_stream_is_off(),
                        help="Ask the model for the whole reply at once "
                             "instead of streaming it. Streaming is ON by "
                             "default wherever the backend declares "
                             "supports_streaming: the answer's own fragments "
                             "go out as answer_delta records while the model "
                             "is still writing, which is the only thing a "
                             "watcher has to show during the last turn of a "
                             "minutes-long mission. Turning it off changes "
                             "nothing else — the same answer record arrives "
                             "at the same moment (env: MISSION_STREAM=off)")
    # Repeatable, and MISSION_SKILL is read in `_skill_values` rather than
    # as a `default=` here, for the reason --mcp-stdio documents above:
    # argparse APPENDS to an `append` action's default, so an operator with
    # MISSION_SKILL set who also typed --skill would silently run under two
    # skills, one of them a skill they had forgotten was in their shell.
    parser.add_argument("--skill", type=Path, action="append", default=None,
                        help="A SKILL.md manifest (or a directory holding "
                             "one), OR the name of a mission pack this "
                             "install ships (--skill analyst) — supplying "
                             "the mission's closed tool set, its prompt and "
                             "its grounding grammar. A path that exists wins. "
                             "REPEATABLE: several skills compose into one "
                             "mission — the FIRST is primary and owns the "
                             "mission's name and its answer shape, the rest "
                             "add tools, prompt and grounding strictness "
                             "(env: MISSION_SKILL, os.pathsep-separated)")
    parser.add_argument("--defer-skills", action="store_true",
                        help="Expose a compact index of the configured skills; "
                             "load full instructions and tool schemas only "
                             "after the mission selects skills. The configured "
                             "permission and sandbox ceiling stays unchanged.")
    parser.add_argument("--active-skill", action="append", default=[],
                        help="Restore a configured skill ID selected in this "
                             "conversation. Repeatable; requires --defer-skills. "
                             "Does not restore permissions or approvals.")
    parser.add_argument("--events", type=str,
                        default=os.getenv("MISSION_EVENTS", ""),
                        help="Write an NDJSON account of the mission AS IT "
                             "HAPPENS: '-' for stdout, 'fd:N' for a pipe the "
                             "parent process passed, or a path. The vocabulary "
                             "is core/runtime/mission_stream.py "
                             "(env: MISSION_EVENTS)")
    parser.add_argument("--control", type=str,
                        default=os.getenv("MISSION_CONTROL", ""),
                        help="Read NDJSON commands INTO the running mission: "
                             "'fd:N' for a pipe the parent process passed, a "
                             "FIFO or a path, or '-' for stdin. One object "
                             "per line: {\"control\": \"inject\", \"text\": "
                             "\"...\"} puts an instruction in front of the "
                             "next model call, \"cancel\" stops the run, "
                             "\"cancel_step\" drops the rest of the current "
                             "step, and \"gate_decision\" answers a gate the "
                             "run is standing at. Bad lines are dropped with "
                             "a line on stderr. The vocabulary is "
                             "core/runtime/control.py (env: MISSION_CONTROL)")
    parser.add_argument("--gate-wait", type=float,
                        default=_env_gate_wait(),
                        metavar="SECONDS",
                        help="How long a run standing at a gate waits, in-turn, "
                             "for a gate_decision on --control before it ends "
                             "the turn at awaiting_approval (the decision then "
                             "arrives on a later turn via --approval). Only "
                             "meaningful with --control; the window is also "
                             "capped by --mission-seconds. 0 = never wait "
                             "(the 0.11 behaviour). Default 300 "
                             "(env: MISSION_GATE_WAIT)")
    parser.add_argument("--gate-tool", action="append", default=None,
                        metavar="NAME",
                        help="A tool this deployment offers and GATES. It is "
                             "shown in the catalogue, marked; naming it ends "
                             "the mission holding the proposed arguments, and "
                             "the call is not made. Repeatable. No flag on a "
                             "mission run answers a gate; the answer arrives "
                             "as a durable record written from outside it.")
    parser.add_argument("--approval", type=str,
                        default=os.getenv("MISSION_APPROVAL", ""),
                        metavar="ID",
                        help="Carry a decision somebody already made into "
                             "this run. The approved tool leaves the gated "
                             "set for THIS run only and the approval is spent "
                             "the moment that tool is dispatched. A pending, "
                             "refused, spent or abandoned record is refused "
                             "at the door, naming the state — nothing "
                             "defaults into a yes (env: MISSION_APPROVAL)")
    # Not mission-mode contract flags, deliberately: see `_decide_approval`
    # and the note in CONTRACT.md. A platform that knows who its people are
    # calls `ApprovalStore.decide` from its own process; this is the operator
    # standing at a terminal with an id in their hand.
    parser.add_argument("--approve", type=str, default=None, metavar="ID",
                        help="Answer a gate YES and exit. Not a mission run: "
                             "no agent is built, no model is asked. Requires "
                             "--decided-by — a decision names who made it")
    parser.add_argument("--refuse", type=str, default=None, metavar="ID",
                        help="Answer a gate NO and exit. Requires "
                             "--decided-by")
    parser.add_argument("--decided-by", type=str, default="", metavar="WHO",
                        help="Who is answering the gate. Free text: this "
                             "framework has no principal system and will not "
                             "invent one, but it refuses a decision signed by "
                             "nobody")
    parser.add_argument("--note", type=str, default="",
                        help="What the decider wants recorded — the reason "
                             "for a no, or a condition on a yes")

    parser.add_argument("--unsandboxed", action="store_true",
                        help="Run tool subprocesses with NO isolation. The "
                             "default is a bwrap sandbox wherever bubblewrap "
                             "is installed (write isolation, network denied "
                             "unless a tool asks, a stripped environment); "
                             "this opts out of it. The env form is "
                             "JUDAIS_LOBI_SANDBOX=none, and =bwrap forces the "
                             "sandbox and refuses if bwrap is absent. In-process "
                             "MCP tools are unaffected either way.")

    parser.add_argument("--md", action="store_true", help="Non-streaming markdown output")
    parser.add_argument("--raw", action="store_true", help="Stream output (default)")

    # tools
    parser.add_argument("--search", action="store_true", help="Perform web search")
    parser.add_argument("--deep", action="store_true", help="Deep search")
    parser.add_argument("--research", action="store_true", help="Perform web research")
    parser.add_argument("--academic", action="store_true",
                        help="Use academic sources for research")
    parser.add_argument("--research-results", type=int, default=5,
                        help="Max search results for research")
    parser.add_argument("--research-pages", type=int, default=3,
                        help="Max pages to fetch for research")
    parser.add_argument("--shell", action="store_true", help="Generate and run shell code")
    parser.add_argument("--python", action="store_true", help="Generate and run Python code")
    parser.add_argument("--install-project", action="store_true",
                        help="Install Python project into elf venv")

    # memory recall
    parser.add_argument("--recall", nargs="+",
                        help="Recall past adventures (n [mode])")
    parser.add_argument("--long-term", type=int, help="Recall N best matches from memory")

    parser.add_argument("--summarize", action="store_true", help="Summarize tool output")
    parser.add_argument("--voice", action="store_true", help="Speak the response aloud (lazy TTS)")
    parser.add_argument("--campaign", action="store_true",
                        help="Run a CAMPAIGN: a plan of missions. The "
                             "message is drafted into a CampaignPlan, the "
                             "plan is approved by a person, and then each "
                             "step runs as its own child mission — its own "
                             "skill, its own effective scopes, with declared "
                             "artifacts handed from one step to the next. "
                             "Implies --mission. Every record carries "
                             "`branch`; the plan and each step's `artifacts` "
                             "ride `step_started`; --resume continues it")
    parser.add_argument("--campaign-plan", type=Path, metavar="FILE",
                        help="Run the CampaignPlan in this JSON or YAML "
                             "file instead of drafting one. Implies "
                             "--mission. With no message, the plan's own "
                             "`objective` is the mission's")
    parser.add_argument("--auto-approve", action="store_true",
                        help="Dispatch a campaign plan WITHOUT asking "
                             "anybody. Without it an unapproved plan ends "
                             "the run at awaiting_approval holding the plan, "
                             "to be approved by --approve <id> and carried "
                             "back with --approval <id> — or edited in "
                             "$EDITOR when a person is at a terminal")

    # RAG
    parser.add_argument("--rag", nargs="+",
                        help="RAG ops: crawl/find/delete/list/status/enhance")
    parser.add_argument("--dir", type=Path, help="Directory for RAG")
    parser.add_argument("--recursive", action="store_true", help="Recurse into directories")
    parser.add_argument("--include", action="append", help="Include globs")
    parser.add_argument("--exclude", action="append", help="Exclude globs")

    args = parser.parse_args()
    # FIRST, before any other check: "what is this?" is a question about
    # the install and not about the run somebody was going to make, and
    # an operator asking it on a host mid-incident must not be answered
    # with a usage error about a positional they did not type.
    if getattr(args, "version", False):
        print(installed_version())
        return
    if getattr(args, "resume", "") and not args.mission:
        parser.error(
            "--resume continues a recorded MISSION; pass --mission with it. "
            "A chat turn keeps its own history and is not a run.")
    if getattr(args, "replay", "") and not args.mission:
        parser.error(
            "--replay re-runs a recorded MISSION; pass --mission with it. "
            "A chat turn keeps its own history and is not a run.")
    if getattr(args, "replay", "") and getattr(args, "resume", ""):
        parser.error(
            "--resume and --replay are two different things to do with one "
            "recording: resume CONTINUES it against a live model, replay "
            "RE-RUNS it from the recorded replies. Pass one.")
    if args.capture and not (args.mission or args.campaign or args.campaign_plan):
        parser.error("--capture is a mission host channel; pass --mission")
    if bool(args.capture_root) != bool(args.capture_until) or args.capture_root and not args.capture:
        parser.error("--capture-root and --capture-until go together, with --capture")
    if args.capture and (args.approve or args.refuse):
        parser.error("captured mission approvals arrive through the verified host control channel")
    os.environ.setdefault("COQUI_TTS_LOG_LEVEL", "ERROR")

    # BEFORE the agent is built, and before anything reads `message`.
    # Answering a gate must share as little as possible with running one:
    # no persona, no memory, no tool bus, no model — nothing that could
    # reach the record except the one function that writes it.
    if args.approve and args.refuse:
        raise SystemExit(
            "--approve and --refuse are the two answers to the same "
            "question. Pass one.")
    if args.approve or args.refuse:
        return _decide_approval(args)
    if (not (args.message or "").strip() and not getattr(args, "resume", "")
            and not getattr(args, "replay", "")
            and getattr(args, "campaign_plan", None) is None):
        # ONE check for the positional, after the two commands that never
        # take one have returned. The remaining exceptions are a resume, a
        # replay and a campaign plan: in all three the objective is already
        # written down — on the recorded run, or in the plan file's own
        # `objective` — and all three refuse a different one rather than
        # quietly run it.
        raise SystemExit(
            "a message is required — the question, or the mission's "
            "objective. The exceptions: `--mission --resume <run-id>` takes "
            "the objective from the run it continues, `--mission --replay "
            "<run-id>` from the run it re-runs, `--campaign-plan <file>` "
            "takes it from the plan, and --approve/--refuse answer a gate "
            "rather than ask anything.")

    if args.capture:
        return _captured_mission(AgentClass, args)

    print(f"{GREEN}👤 You: {args.message}{RESET}")

    # --- instantiate Elf ---
    elf, name = _build_agent(AgentClass, args)
    style = getattr(elf, "text_color", "cyan")
    provider_name = elf.client.provider.upper()
    console.print(f"🧠 Using provider: {provider_name} | Model: {elf.model}", style=style)

    # --- mission mode (the model chooses the tools) ---
    #
    # A campaign is mission mode. It used to be a branch of its own, three
    # hundred lines below this one, running a second dispatcher over the
    # coding kernel: no run store, no `--approval`, no supervisor, nothing
    # on the wire and no resume — the whole of what the mission path had
    # earned, absent from the surface that most needed it. It is
    # `CampaignRunner` now, built where the staged runner is built and out
    # of the same six objects.
    if args.mission or args.campaign or args.campaign_plan:
        return _run_mission(elf, args, name, style)

    # --- lazy voice registration ---
    if args.voice:
        try:
            from core.tools.speak_text import SpeakTextTool
            elf.tools.register_tool("speak_text", SpeakTextTool())
        except Exception as e:
            console.print(f"⚠️ Voice unavailable: {e}", style="yellow")

    # --- RAG handling ---
    if args.rag:
        subcmd = args.rag[0]
        query = " ".join(args.rag[1:]) if len(args.rag) > 1 else args.message
        hits, msg = elf.handle_rag(subcmd, query, args.dir,
                                   recursive=args.recursive,
                                   includes=args.include, excludes=args.exclude)
        if msg:
            console.print(msg, style=style)
            if not args.secret:
                elf.memory.add_short("system", msg)
        if hits:
            console.print(f"📚 Injected {len(hits)} RAG hits", style=style)
        if subcmd != "enhance":
            return

    # --- memory management ---
    if args.empty:
        elf.reset_history()
        console.print("🧹 Starting fresh.", style=style)
    if args.purge:
        elf.purge_memory()
        console.print(f"🧠 {name} purged long-term memory.", style=style)

    elf.enrich_with_memory(args.message)
    if args.search:
        elf.enrich_with_search(args.message, deep=args.deep)
        console.print(f"🔍 {name} searching...", style=style)
    if args.research:
        elf.enrich_with_research(
            args.message,
            max_results=args.research_results,
            max_pages=args.research_pages,
            mode="academic" if args.academic else "web",
        )
        console.print(f"📚 {name} researching...", style=style)

    if args.recall:
        n = int(args.recall[0])
        mode = args.recall[1] if len(args.recall) > 1 else None
        rows = elf.recall_adventures(n=n, mode=mode)
        reflection = elf.format_recall(rows) if rows else None
        if reflection:
            console.print(f"📖 Recall:\n{reflection}", style=style)
    else:
        reflection = None

    # =====================================================
    # 🧩 Restored Code Execution Hooks
    # =====================================================
    try:
        if args.python:
            code, result, success, summary = elf.run_python_task(args.message, reflection, summarize=args.summarize)
            console.print(f"🧠 {name} wrote Python:\n{code}", style=style)
            console.print(f"💥 Result:\n{result}", style=style)
            if summary:
                console.print(f"🧾 Summary:\n{summary}", style=style)
            return

        if args.shell:
            cmd, result, success, summary = elf.run_shell_task(args.message, reflection, summarize=args.summarize)
            console.print(f"🧠 {name} executed shell:\n{cmd}", style=style)
            console.print(f"💥 Output:\n{result}", style=style)
            if summary:
                console.print(f"🧾 Summary:\n{summary}", style=style)
            return
    except Exception as e:
        console.print(f"\n❌ Code execution error: {e}", style="red")
        return

    # =====================================================
    # 🧠 Normal Chat Path
    # =====================================================
    try:
        if args.md:
            reply = elf.chat(args.message, stream=False)
            console.print(Markdown(f"🧞 **{name}:** {reply}"), style=style)
            if args.voice:
                elf.tools.run("speak_text", strip_markdown(reply))
        else:
            resp_iter = elf.chat(args.message, stream=True)
            console.print(f"🧞 {name}: ", style=style, end="")
            reply = ""
            for chunk in resp_iter:
                if hasattr(chunk, "choices"):
                    delta = getattr(chunk.choices[0], "delta", None)
                    content = getattr(delta, "content", None) if delta else None
                    if content:
                        console.print(content, style=style, end="")
                        reply += content
            print()
            if args.voice and reply:
                elf.tools.run("speak_text", reply)

        if not args.secret:
            elf.history.append({"role": "assistant", "content": reply})
            elf.save_history()
            elf.remember(args.message, reply)

    except Exception as e:
        console.print(f"\n❌ Error: {e}", style="red")


def main_lobi():
    from lobi import Lobi
    _main(Lobi)


def main_judais():
    from judais import JudAIs
    _main(JudAIs)


#: Where Tai's ``PersonalityConfig`` is looked for, in order, and why the
#: search is two sources long rather than five.
#:
#: Tai's personality is content, and it belongs to whoever operates Tai —
#: on purpose, so that a claim Tai makes about governance sits under the
#: test suite that owns the governance. That makes it the one personality
#: this framework ships without shipping: judais-lobi has to find a file
#: it does not contain.
#:
#: It used to do that by guessing. Three fixed directories under ``$HOME``
#: and a sibling of the cwd, plus a deployment's own source layout frozen
#: into a relative-path constant — one developer's laptop, shipped inside
#: a package to every other machine. A guess that lands on the *wrong*
#: checkout is worse than no guess at all: it produces an agent whose
#: stated rules are not the rules it loaded, which is the exact failure
#: this resolution exists to prevent.
#:
#: What is left is what can be right by construction. An operator's
#: explicit path always wins. Otherwise the deployment package's own
#: resource, because if it imports, its ``tai.toml`` is the one matching
#: the code in that same environment. Nothing else is consulted, and
#: nothing is invented: the third outcome is a refusal that names what was
#: consulted.
TAI_PERSONALITY_ENV = ("TAI_PERSONALITY", "ELF_PERSONALITY")


def _personality_default():
    """The persona file an environment set, or ``None`` — for any entry.

    The order is :data:`TAI_PERSONALITY_ENV`: ``TAI_PERSONALITY`` first,
    then ``ELF_PERSONALITY``, then nothing, which leaves whichever
    built-in personality the typed entry point carries.  Two names
    because :data:`core.runtime.contract.ENV_VARS` publishes two:
    ``ELF_PERSONALITY`` is the historical one the reference deployment
    exports into the agent's environment, and ``TAI_PERSONALITY`` is the
    one the contract names.

    Until this read both, only :func:`main_tai` honoured
    ``TAI_PERSONALITY``.  The ``--personality`` default read
    ``ELF_PERSONALITY`` alone, so a consumer that set the *published*
    name and spawned ``judais --mission`` — the documented way to run a
    mission — got the JudAIs persona, and nothing on any stream said so.

    The published name wins where both are set.  Nothing regresses on
    that choice: the reference deployment exports only the historical
    one, so the two are never both set by anything that exists today,
    and a process that sets both has named the specific one on purpose.

    Unlike :func:`tai_personality_path` this does **not** require the
    file to exist.  A path that points nowhere becomes
    ``PersonalityConfig.from_file``'s "No personality file at ..." —
    which names the typo — rather than a silent fall-through to a
    built-in persona under an operator who believes they replaced it.
    """
    for var in TAI_PERSONALITY_ENV:
        found = _env_path(var)
        if found is not None:
            return found
    return None


#: The deployment package whose installed resources are consulted, and the
#: file inside it. Named in one place so the refusal cannot drift from the
#: lookup: an error message that names a package the code no longer tries
#: is a message that sends an operator to fix the wrong thing.
TAI_PERSONALITY_PACKAGE = "taipan.agent.personalities"
TAI_PERSONALITY_RESOURCE = "tai.toml"


def _installed_personality():
    """Tai's personality from the installed deployment package, or ``None``.

    The import is guarded and a missing package is an ordinary ``None``,
    not an error: this framework is installable and runnable on its own,
    and a deployment that is simply not present here is the common case
    rather than a fault.
    """
    try:
        from importlib.resources import files
        resource = files(TAI_PERSONALITY_PACKAGE) / TAI_PERSONALITY_RESOURCE
        if resource.is_file():
            return Path(str(resource))
    except (ImportError, ModuleNotFoundError, TypeError,
            AttributeError, OSError):
        pass
    return None


def tai_personality_path():
    """Tai's personality file, or ``None`` — never a guess.

    Returning ``None`` rather than a plausible default is the point. A
    missing personality would mean Tai starting on whatever config it was
    handed while still calling itself Tai in the banner. :func:`main_tai`
    turns ``None`` into a sentence naming exactly what was consulted.
    """
    for var in TAI_PERSONALITY_ENV:
        candidate = _env_path(var)
        if candidate and candidate.exists():
            return candidate
    return _installed_personality()


def _personality_refusal() -> str:
    """What was consulted, in the order it was consulted, and the fix.

    Composed from the constants above rather than typed out, and it
    distinguishes an env var that is unset from one that points at a file
    that is not there — the second is a typo, the first is a missing
    export, and they are not the same repair.
    """
    consulted = []
    for var in TAI_PERSONALITY_ENV:
        raw = (os.getenv(var) or "").strip()
        state = f"set to {raw!r}, which is not a file" if raw else "unset"
        consulted.append(f"  ${var} — {state}")
    consulted.append(
        f"  the installed {TAI_PERSONALITY_PACKAGE.split('.')[0]!r} package "
        f"({TAI_PERSONALITY_PACKAGE}/{TAI_PERSONALITY_RESOURCE}) — not found"
    )
    return (
        "Cannot find Tai's personality file (tai.toml).\n\n"
        "Tai's personality is content and belongs to the deployment that "
        "operates Tai, so that what Tai says about governance is tested "
        "against the governance itself. This framework does not contain "
        "it, and it does not guess at where a checkout of one might be.\n\n"
        "Consulted, in this order:\n"
        + "\n".join(consulted)
        + "\n\nPoint it at a file:\n"
        f"  export {TAI_PERSONALITY_ENV[0]}=/path/to/tai.toml\n"
        "  python main.py tai <message> --personality /path/to/tai.toml"
    )


def main_tai():
    """The mission-agent personality, by name.

    Everything Tai *is* lives in the TOML — the persona, the governance
    rules, the default provider and model. This function contributes one
    thing: that ``tai`` is a name you can type, and that typing it is
    enough.
    """
    import sys

    from core.agent import Agent

    if "--personality" not in sys.argv:
        found = tai_personality_path()
        if found is None:
            print(_personality_refusal(), file=sys.stderr)
            sys.exit(2)
        sys.argv += ["--personality", str(found)]

    _main(Agent)
