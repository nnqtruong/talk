#!/usr/bin/env python3
"""duet serve - JSONL backend for the VS Code extension. Protocol v1 (draft).

The extension is a thin UI. All the substance - prompts, personas, context,
schema, the two CLIs, streaming - stays here in Python. Reimplementing any of
it in JavaScript would mean two versions to keep honest.

The complete contract lives in docs/protocol-v1.md; fixtures under
tests/fixtures/ are captured from this process running --fake. In brief:

in:   {"id": 1, "cmd": "ask", "conversationId": "c", "question": "...",
       "settings": {...}}
      {"id": 2, "cmd": "cancel", "target": 1, "conversationId": "c"}
      {"id": 3, "cmd": "ping" | "probe" | "sessions"}
      {"id": 4, "cmd": "attach" | "reset" | "forget", "conversationId": "c"}

out:  {"event": "ready", "protocolVersion": 1, ...}    always first
      {"id": 1, "event": "queued" | "start" | "stage" | "delta" | "message"}
      {"id": 1, "event": "error", ...}                 informational, never terminal
      {"id": 1, "event": "done", "status": "complete|cancelled|failed", ...}
      {"id": 2, "event": "cancelAck", "target": 1,
                "result": "signalled|alreadyTerminal|notFound"}
      {"id": 4, "event": "attached" | "reset" | "forgotten" | "sessions", ...}
      {"event": "warning", "message": "..."}

Terminal rule (#2/#3): every accepted ask emits exactly one `done`, and `done`
alone is terminal. Cancelling a queued ask emits its `done(cancelled)`
immediately; dispatch later discards the settled request silently.

Subscriptions only: both CLIs run on their logged-in accounts. API key
variables are stripped from every child environment (duet.subscription_env),
so a stray ANTHROPIC_API_KEY/OPENAI_API_KEY can never silently switch a run
from the user's plan to per-token API billing.

stdout carries protocol only. Diagnostics go to stderr.
"""

from __future__ import annotations

import asyncio
import json
import queue
import shutil
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import chat
import duet
import sessions

PROTOCOL_VERSION = 1
PROTOCOL_STATUS = "draft"  # frozen to "stable" by #10 after consumer validation
BACKEND_VERSION = "0.1.0"
CAPABILITIES = [
    "ask", "cancel", "cancelAck", "attach", "reset", "forget", "sessions",
    "probe", "ping", "statusModel", "dataRoot", "providerVersions",
]

_LOCK = threading.Lock()


def emit(payload: dict[str, Any]) -> None:
    with _LOCK:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
        sys.stdout.flush()


def log(message: str) -> None:
    sys.stderr.write(f"[duet serve] {message}\n")
    sys.stderr.flush()


# ----------------------------------------------------------------------
# settings coming from the extension
# ----------------------------------------------------------------------

_EFFORTS = ("", "low", "medium", "high", "xhigh", "max")


def _int(raw: dict[str, Any], key: str, default: int, *, low: int, high: int) -> int:
    """Read an int, defaulting only when absent, rejecting out-of-range values.

    `int(raw.get("rounds") or 1)` looks harmless and silently turns an explicit
    0 into 1, so asking for no critique round bought two extra calls. And a
    silently clamped wild value (timeout=10**9) is a validation failure the
    sender needs to hear about, not accommodate.
    """
    value = raw.get(key)
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise duet.DuetError(f"setting {key!r} must be a number")
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise duet.DuetError(f"setting {key!r} is not a number: {value!r}")
    if not low <= number <= high:
        raise duet.DuetError(f"setting {key!r} must be between {low} and {high}, got {number}")
    return number


def _choice(raw: dict[str, Any], key: str, default: str, allowed: tuple[str, ...]) -> str:
    value = raw.get(key)
    if value is None or value == "":
        return default
    if not isinstance(value, str) or value not in allowed:
        raise duet.DuetError(f"setting {key!r} must be one of {', '.join(a or '(empty)' for a in allowed)}")
    return value


def _repo(raw: dict[str, Any], profile: str) -> Path:
    """The directory both speakers may read.

    Defaulting to the working directory reads as harmless and is not: the
    backend's working directory is wherever serve.py lives, so with no folder
    open in VS Code the software profile handed both CLIs duet's own source
    instead of the user's code, and said nothing. The extension refuses that
    case before sending; this is the half a client cannot talk its way past.
    """
    given = str(raw.get("repo") or "").strip()
    if not given:
        if profile == "software":
            raise duet.DuetError(
                "no repository to read: open a folder in VS Code, or switch to the general profile"
            )
        return Path.cwd()
    repo = Path(given).expanduser()
    if not repo.is_dir():
        raise duet.DuetError(f"not a directory: {repo}")
    return repo.resolve()


def build_settings(raw: dict[str, Any]) -> chat.Settings:
    if not isinstance(raw, dict):
        raise duet.DuetError("settings must be an object")
    profile = _choice(raw, "profile", "software", tuple(sorted(duet.PROFILES)))
    context = raw.get("context") or []
    if not isinstance(context, list) or any(not isinstance(p, str) for p in context):
        raise duet.DuetError("setting 'context' must be a list of file patterns")
    return chat.Settings(
        mode=_choice(raw, "mode", "parallel", ("parallel", "dialogue")),
        profile=profile,
        personas=raw.get("personas") is not False,
        rounds=_int(raw, "rounds", 1, low=0, high=8),
        turns=_int(raw, "turns", 6, low=1, high=24),
        first=_choice(raw, "first", "fable", ("fable", "sol")),
        synthesizer=_choice(raw, "synthesizer", "none", ("claude", "codex", "none")),
        schema=bool(raw.get("schema")),
        repo=_repo(raw, profile),
        context_patterns=list(context),
        claude_model=str(raw.get("claudeModel") or ""),
        claude_effort=_choice(raw, "claudeEffort", "", _EFFORTS),
        codex_model=str(raw.get("codexModel") or ""),
        codex_effort=str(raw.get("codexEffort") or ""),
        timeout=_int(raw, "timeout", 900, low=30, high=3600),
    )


def make_speakers(settings: chat.Settings, claude_bin: str, codex_bin: str) -> tuple[duet.Speaker, duet.Speaker]:
    prof = duet.PROFILES.get(settings.profile, duet.SOFTWARE)
    fable = duet.Speaker(
        "Fable", "claude", claude_bin or "claude", settings.claude_model,
        duet.load_persona("fable", prof.fable_persona,
                          enabled=settings.personas, profile=prof.name),
        settings.claude_effort,
    )
    sol = duet.Speaker(
        "Sol", "codex", codex_bin or duet.find_codex(None), settings.codex_model,
        duet.load_persona("sol", prof.sol_persona,
                          enabled=settings.personas, profile=prof.name),
        settings.codex_effort,
    )
    return fable, sol


# ----------------------------------------------------------------------
# provider probing - versions and advisory auth, never model calls
# ----------------------------------------------------------------------


def _auth_claude(path: str) -> dict[str, Any]:
    """Advisory only: `claude auth status --json` proves a login state was
    *reported*, never that the next paid request will succeed (#7)."""
    try:
        proc = subprocess.run([path, "auth", "status", "--json"],
                              capture_output=True, text=True, timeout=10,
                              env=duet.subscription_env())
        data = json.loads(proc.stdout.strip() or "{}")
        if isinstance(data, dict) and "loggedIn" in data:
            return {"supported": True, "loggedIn": bool(data["loggedIn"]),
                    "method": str(data.get("authMethod") or "")}
    except (OSError, subprocess.TimeoutExpired, json.JSONDecodeError):
        pass
    return {"supported": False}


def _auth_codex(path: str) -> dict[str, Any]:
    try:
        proc = subprocess.run([path, "login", "status"],
                              capture_output=True, text=True, timeout=10,
                              env=duet.subscription_env())
        text = (proc.stdout + proc.stderr).lower()
        if "logged in" in text:
            return {"supported": True, "loggedIn": "not logged in" not in text}
    except (OSError, subprocess.TimeoutExpired):
        pass
    return {"supported": False}


def provider_info(claude_bin: str, codex_bin: str, *, fake: bool) -> dict[str, Any]:
    """Resolved path, version, isolation-flag support, and advisory auth for
    both CLIs. The path+version pair names the binary *this backend will
    spawn* - dev machines demonstrably carry several claude versions at once.
    In fake mode nothing is executed: CI has no CLIs and needs none."""
    if fake:
        stub = {"path": "", "version": "", "auth": {"supported": False}}
        return {"claude": {**stub, "isolationMissing": []}, "codex": dict(stub)}

    def find(name: str) -> str:
        return shutil.which(name) or (str(Path(name).resolve()) if Path(name).is_file() else "")

    claude_path = find(claude_bin or "claude")
    codex_path = find(codex_bin or duet.find_codex(None))
    claude: dict[str, Any] = {"path": claude_path, "version": "", "isolationMissing": [], "auth": {"supported": False}}
    codex: dict[str, Any] = {"path": codex_path, "version": "", "auth": {"supported": False}}
    if claude_path:
        claude["version"] = duet.cli_version(claude_path)
        claude["isolationMissing"] = duet.missing_isolation_flags(claude_path)
        claude["auth"] = _auth_claude(claude_path)
    if codex_path:
        codex["version"] = duet.cli_version(codex_path)
        codex["auth"] = _auth_codex(codex_path)
    return {"claude": claude, "codex": codex}


# ----------------------------------------------------------------------
# one ask
# ----------------------------------------------------------------------


@dataclass
class Conversation:
    """One tab. Everything here used to live on Runner and leak between tabs."""

    cid: str
    cancel: threading.Event = field(default_factory=threading.Event)
    cost: float = 0.0
    calls: int = 0
    # The persisted record is the source of truth for what may enter a prompt.
    record: dict[str, Any] = field(default_factory=dict)


@dataclass
class RunState:
    """Terminal outcome of one ask. The first cause to occur wins: a provider
    failure observed before a Stop stays `failed`; a Stop observed first stays
    `cancelled` even if teardown later surfaces provider errors (#2)."""

    cause: str = ""   # "" -> complete
    reason: str = ""
    code: str = ""

    def fail(self, reason: str, code: str = "provider") -> None:
        if not self.cause:
            self.cause, self.reason, self.code = "failed", reason, code

    def cancelled(self) -> None:
        if not self.cause:
            self.cause = "cancelled"

    @property
    def status(self) -> str:
        return self.cause or "complete"


class Runner:
    def __init__(self, *, fake: bool, claude_bin: str, codex_bin: str,
                 store: sessions.SessionStore) -> None:
        self.fake = fake
        self.claude_bin = claude_bin
        self.codex_bin = codex_bin
        self.conversations: dict[str, Conversation] = {}
        self.store = store
        # Guards the ask bookkeeping below. The reader thread and the dispatch
        # loop both touch it; the ordering is what stops cancel.clear() from
        # swallowing a cancel that arrived while the ask was still queued.
        self.state = threading.Lock()
        self.active_id: Any = None
        self.active_cid: str | None = None
        self.pending: dict[Any, str] = {}   # queued ask id -> conversationId
        self.cancelled: set[Any] = set()    # queued ids already settled by cancel
        self.settled: dict[Any, None] = {}  # ordered set of terminal ask ids

    def conversation(self, cid: str) -> Conversation:
        conv = self.conversations.get(cid)
        if conv is None:
            record, load_error = self.store.load_checked(cid)
            if load_error:
                emit({"event": "warning", "conversationId": cid, "message": load_error})
            conv = Conversation(cid=cid, record=record)
            self.conversations[cid] = conv
        return conv

    def is_active(self, cid: str) -> bool:
        with self.state:
            return self.active_cid == cid

    def settle(self, request_id: Any) -> None:
        self.settled[request_id] = None
        while len(self.settled) > 1000:
            self.settled.pop(next(iter(self.settled)))

    # ---- context ----

    def context_for(self, conv: Conversation, settings: chat.Settings) -> str:
        blocks = []
        try:
            ctx = duet.load_context(settings.context_patterns, None, settings.repo)
            if ctx.files:
                blocks.append(ctx.block(duet.PROFILES.get(settings.profile, duet.SOFTWARE)))
            for note in ctx.warnings:
                emit({"event": "warning", "message": note})
        except duet.DuetError as exc:
            emit({"event": "warning", "message": str(exc).splitlines()[0]})
        # Current generation only, status complete only - see sessions.prompt_exchanges.
        recent = sessions.prompt_exchanges(conv.record)
        if recent:
            parts = ["## Earlier in this conversation", "",
                     "The human asked these before; you were both present.", ""]
            for exchange in recent:
                parts += [f"**Human:** {exchange['question']}", ""]
                for who, text in exchange["replies"]:
                    body = text if len(text) < 1200 else text[:1200] + " [...]"
                    parts += [f"**{who}:** {body}", ""]
            blocks.append("\n".join(parts))
        return "\n\n".join(blocks)

    # ---- entry ----

    async def ask(self, conv: Conversation, request_id: Any, question: str,
                  settings: chat.Settings) -> None:
        run = RunState()
        started = time.monotonic()
        collected: list[tuple[str, str]] = []

        fable, sol = make_speakers(settings, self.claude_bin, self.codex_bin)
        if not self.fake:
            for speaker in (fable, sol):
                try:
                    speaker.resolve()
                except duet.DuetError as exc:
                    run.fail(str(exc), code="missing-cli")
            if not run.cause and duet.missing_isolation_flags(fable.resolve()):
                # Fail closed (#9): a claude that cannot pin the read-only,
                # no-user-config, no-persistence contract does not run at all.
                run.fail(
                    "this claude CLI does not support required isolation flags: "
                    + ", ".join(duet.missing_isolation_flags(fable.resolve())),
                    code="isolation-unsupported",
                )
        if run.cause:
            self.finish(conv, request_id, run, collected, started, question)
            return

        calls = (settings.turns if settings.mode == "dialogue" else 2 + 2 * settings.rounds)
        calls += 0 if settings.synthesizer == "none" else 1
        plan = (f"dialogue, {settings.turns} turns, {settings.first} opens"
                if settings.mode == "dialogue"
                else f"parallel, {settings.rounds} exchange(s)")
        self.emit_for(conv, {"id": request_id, "event": "start", "calls": calls,
              "plan": plan, "profile": settings.profile, "personas": settings.personas,
              "fable": {"model": fable.model or "config", "effort": fable.effort or "config"},
              "sol": {"model": sol.model or "config", "effort": sol.effort or "config"}})

        context = self.context_for(conv, settings)
        try:
            if settings.mode == "dialogue":
                await self.dialogue(conv, request_id, question, settings, fable, sol,
                                    context, collected, run)
            else:
                await self.parallel(conv, request_id, question, settings, fable, sol,
                                    context, collected, run)
        except duet.DuetError as exc:
            run.fail(str(exc), code="backend")
            self.emit_for(conv, {"id": request_id, "event": "error",
                                 "code": "backend", "message": str(exc)})
        except Exception as exc:  # never take the server down with one bad ask
            log(f"ask failed: {type(exc).__name__}: {exc}")
            run.fail(f"{type(exc).__name__}: {exc}", code="internal")
            self.emit_for(conv, {"id": request_id, "event": "error",
                                 "code": "internal", "message": f"{type(exc).__name__}: {exc}"})

        if conv.cancel.is_set():
            run.cancelled()
        self.finish(conv, request_id, run, collected, started, question)

    def finish(self, conv: Conversation, request_id: Any, run: RunState,
               collected: list[tuple[str, str]], started: float, question: str) -> None:
        """The single terminal path: persist whatever partial output exists with
        its canonical status, then emit the one `done`. A persistence failure is
        a terminal ask failure, not a process crash."""
        if collected:
            try:
                conv.record = self.store.append(
                    conv.cid, question, collected,
                    status=run.status, reason=run.reason)
            except OSError as exc:
                run.fail(f"could not persist the exchange: {exc}", code="persistence")
        payload: dict[str, Any] = {
            "id": request_id, "event": "done", "status": run.status,
            "calls": conv.calls, "cost": round(conv.cost, 6),
            "seconds": round(time.monotonic() - started, 1),
        }
        if run.reason:
            payload["reason"] = sessions.clean_reason(run.reason)
        if run.code:
            payload["code"] = run.code
        # Settle before emitting: once a client has seen `done`, a cancel for
        # this id must deterministically ack `alreadyTerminal`, never race the
        # active-id bookkeeping.
        with self.state:
            self.settle(request_id)
        self.emit_for(conv, payload)

    def emit_for(self, conv: Conversation, payload: dict[str, Any]) -> None:
        """Every message carries its conversation, so a tab can ignore other tabs."""
        emit({**payload, "conversationId": conv.cid})

    # ---- shared ----

    def report(self, conv: Conversation, request_id: Any, speaker: str, stage: str,
               res: chat.StreamResult, collected: list[tuple[str, str]],
               run: RunState) -> bool:
        """Fold one speaker result in: message event on success, error event and
        run-state update on failure. Partial text is kept for display either way;
        the exchange's status decides whether any of it may re-enter a prompt."""
        conv.calls += 1
        if res.error:
            if res.cause == "cancelled":
                run.cancelled()
            elif res.cause != "aborted":  # a wound-down sibling is a consequence, not a cause
                run.fail(f"{speaker}: {res.error}")
            self.emit_for(conv, {"id": request_id, "event": "error", "code": "provider",
                                 "message": f"{speaker}: {res.error}", "speaker": speaker})
            if res.text.strip():
                collected.append((speaker, res.text))
            return False
        if res.cost_usd:
            conv.cost += res.cost_usd
        narration = res.items[:-1] if len(res.items) > 1 else []
        body = res.items[-1] if res.items else res.text
        self.emit_for(conv, {"id": request_id, "event": "message", "speaker": speaker, "stage": stage,
              "text": body, "narration": narration, "full": res.text,
              "cost": res.cost_usd, "model": res.model, "tokens": res.tokens})
        collected.append((speaker, res.text))
        return True

    async def run_one(self, conv: Conversation, speaker: duet.Speaker, prompt: str,
                      settings: chat.Settings, *, request_id: Any,
                      abort: threading.Event | None = None) -> chat.StreamResult:
        def on_delta(text: str) -> None:
            self.emit_for(conv, {"id": request_id, "event": "delta",
                                 "speaker": speaker.name, "text": text})

        return await chat.stream_speaker(
            speaker, prompt, repo=settings.repo, timeout=settings.timeout,
            fake=self.fake, on_delta=on_delta, cancel=conv.cancel, abort=abort,
        )

    # ---- modes ----

    async def parallel(self, conv: Conversation, request_id: Any, question: str,
                       settings: chat.Settings, fable: duet.Speaker, sol: duet.Speaker,
                       context: str, collected: list[tuple[str, str]], run: RunState) -> None:
        spec = duet.DEFAULT_SCHEMA if settings.schema else None
        prof = duet.PROFILES.get(settings.profile, duet.SOFTWARE)

        async def stage(title: str, status: str,
                        prompts: dict[str, str]) -> dict[str, chat.StreamResult]:
            """Run both speakers; the moment one fails, wind the other down via
            the internal abort signal - never the user's cancel Event (#2)."""
            self.emit_for(conv, {"id": request_id, "event": "stage",
                                 "stage": title, "status": status})
            abort = threading.Event()
            results: dict[str, chat.StreamResult] = {}

            async def one(speaker: duet.Speaker) -> None:
                res = await self.run_one(conv, speaker, prompts[speaker.name],
                                         settings, request_id=request_id, abort=abort)
                results[speaker.name] = res
                if res.error and res.cause not in ("cancelled", "aborted"):
                    abort.set()

            await asyncio.gather(one(fable), one(sol))
            for name in ("Fable", "Sol"):
                if name in results:
                    self.report(conv, request_id, name, title, results[name], collected, run)
            return results

        results = await stage(
            "Independent answer", "both answering independently",
            {
                "Fable": duet.opening_prompt(fable, question, repo=settings.repo,
                                             other="Sol", spec=spec, context=context, profile=prof),
                "Sol": duet.opening_prompt(sol, question, repo=settings.repo,
                                           other="Fable", spec=spec, context=context, profile=prof),
            },
        )
        if run.cause or conv.cancel.is_set():
            return
        latest = {name: res.text for name, res in results.items()}

        for turn in range(1, settings.rounds + 1):
            prompts = {}
            for speaker, other in ((fable, "Sol"), (sol, "Fable")):
                prompts[speaker.name] = duet.exchange_prompt(
                    speaker, question, repo=settings.repo, other=other,
                    other_text=latest.get(other, ""), own_text=latest.get(speaker.name, ""),
                    turn=turn, final_turn=turn == settings.rounds, spec=spec,
                    context=context, profile=prof)
            results = await stage(f"Exchange {turn}", f"exchange {turn} of {settings.rounds}", prompts)
            if run.cause or conv.cancel.is_set():
                return
            latest = {name: res.text for name, res in results.items()}

        await self.synthesise(conv, request_id, question, settings, fable, sol, collected, run)

    async def dialogue(self, conv: Conversation, request_id: Any, question: str,
                       settings: chat.Settings, fable: duet.Speaker, sol: duet.Speaker,
                       context: str, collected: list[tuple[str, str]], run: RunState) -> None:
        order = [fable, sol] if settings.first == "fable" else [sol, fable]
        history: list[tuple[str, str]] = []

        for turn in range(1, settings.turns + 1):
            if run.cause or conv.cancel.is_set():
                return
            speaker, other = order[(turn - 1) % 2], order[turn % 2]
            stage = f"Turn {turn}"
            self.emit_for(conv, {"id": request_id, "event": "stage", "stage": stage,
                  "status": f"{speaker.name}, turn {turn} of {settings.turns}",
                  "speaker": speaker.name})
            prompt = duet.dialogue_prompt(
                speaker, question, repo=settings.repo, other=other.name,
                history=history, turn=turn, total=settings.turns, context=context,
                profile=duet.PROFILES.get(settings.profile, duet.SOFTWARE))
            res = await self.run_one(conv, speaker, prompt, settings, request_id=request_id)
            if not self.report(conv, request_id, speaker.name, stage, res, collected, run):
                return
            history.append((speaker.name, res.text))

            tail = res.text.rstrip()[-40:]
            if duet.CONVERGED in tail or duet.IMPASSE in tail:
                marker = duet.CONVERGED if duet.CONVERGED in tail else duet.IMPASSE
                self.emit_for(conv, {"id": request_id, "event": "stage", "stage": "ended",
                      "status": f"{speaker.name} called {marker}"})
                break

        await self.synthesise(conv, request_id, question, settings, fable, sol, collected, run)

    async def synthesise(self, conv: Conversation, request_id: Any, question: str,
                         settings: chat.Settings, fable: duet.Speaker, sol: duet.Speaker,
                         collected: list[tuple[str, str]], run: RunState) -> None:
        if settings.synthesizer == "none" or run.cause or conv.cancel.is_set() or not collected:
            return
        speaker = fable if settings.synthesizer == "claude" else sol
        transcript = "\n\n".join(f"## {who}\n\n{text}" for who, text in collected)
        self.emit_for(conv, {"id": request_id, "event": "stage", "stage": "Synthesis",
              "status": f"{speaker.name} writing the synthesis", "speaker": speaker.name})
        res = await self.run_one(
            conv, speaker,
            duet.synthesis_prompt(question, transcript, synthesizer=speaker.name),
            settings, request_id=request_id)
        # Synthesis is a required stage once configured: its failure fails the
        # exchange even though every turn before it completed.
        self.report(conv, request_id, speaker.name, "Synthesis", res, collected, run)


# ----------------------------------------------------------------------
# loop
# ----------------------------------------------------------------------


def ready_payload(runner: Runner, claude_bin: str, codex_bin: str,
                  data_root: str) -> dict[str, Any]:
    return {
        "event": "ready",
        "protocolVersion": PROTOCOL_VERSION,
        "protocolStatus": PROTOCOL_STATUS,
        "backendVersion": BACKEND_VERSION,
        "capabilities": CAPABILITIES,
        "fake": runner.fake,
        "providers": provider_info(claude_bin, codex_bin, fake=runner.fake),
        "cwd": str(Path.cwd()),
        "dataRoot": data_root,
        "sessionsDir": str(runner.store.dir),
        "syncWarning": duet.sync_warning(runner.store.dir) or "",
    }


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="serve.py", description="JSONL backend for the duet VS Code extension")
    parser.add_argument("--fake", action="store_true", help="canned answers, zero calls")
    parser.add_argument("--claude-bin", default="")
    parser.add_argument("--codex-bin", default="")
    parser.add_argument("--data-root", default="",
                        help="directory for sessions; tests and the extension pass "
                             "their own so nothing touches the user's real data")
    args = parser.parse_args(argv)

    data_root = str(Path(args.data_root).expanduser().resolve()) if args.data_root else ""
    store = sessions.SessionStore(Path(data_root) / "sessions" if data_root else None)
    runner = Runner(fake=args.fake, claude_bin=args.claude_bin,
                    codex_bin=args.codex_bin, store=store)
    commands: queue.Queue = queue.Queue()
    DEFAULT_CID = "default"

    def cid_of(message: dict[str, Any]) -> str:
        return str(message.get("conversationId") or DEFAULT_CID)

    def ack_cancel(message: dict[str, Any], target: Any, result: str, cid: str) -> None:
        payload: dict[str, Any] = {"event": "cancelAck", "target": target,
                                   "result": result, "conversationId": cid}
        if message.get("id") is not None:
            payload["id"] = message["id"]
        emit(payload)

    def reader() -> None:
        """Reads stdin. Cancel and idle session commands land here so they do
        not wait behind a ten-minute run. Ordering with dispatch() matters: a
        cancel for a queued ask settles it here, and dispatch discards settled
        ids before clearing the conversation's Event - the other order silently
        swallows an early cancel."""
        for raw in sys.stdin:
            raw = raw.strip()
            if not raw:
                continue
            try:
                message = json.loads(raw)
            except json.JSONDecodeError:
                emit({"event": "error", "code": "bad-json",
                      "message": f"bad JSON: {raw[:120]}"})
                continue
            if not isinstance(message, dict):
                emit({"event": "error", "code": "bad-request",
                      "message": "each line must be a JSON object"})
                continue
            cmd = message.get("cmd")
            cid = cid_of(message)

            if cmd == "cancel":
                target = message.get("target")
                with runner.state:
                    if target is None:
                        # Cancel by conversation: the active ask of this tab.
                        if runner.active_cid == cid and runner.active_id is not None:
                            runner.conversation(cid).cancel.set()
                            ack_cancel(message, runner.active_id, "signalled", cid)
                        else:
                            ack_cancel(message, None, "notFound", cid)
                        continue
                    if target in runner.settled:
                        # Checked before the active id: a finished ask settles
                        # before its `done` is emitted, but the dispatch loop
                        # clears active_id a moment later - in that window the
                        # id is both "settled" and "active", and settled wins.
                        ack_cancel(message, target, "alreadyTerminal", cid)
                        continue
                    if target == runner.active_id:
                        runner.conversation(str(runner.active_cid)).cancel.set()
                        ack_cancel(message, target, "signalled", cid)
                        continue
                    if target in runner.pending:
                        # Settle the queued ask now with its one terminal event;
                        # dispatch will discard it silently when its turn comes.
                        target_cid = runner.pending.pop(target)
                        runner.cancelled.add(target)
                        runner.settle(target)
                        emit({"id": target, "conversationId": target_cid,
                              "event": "done", "status": "cancelled",
                              "calls": 0, "cost": 0, "seconds": 0})
                        ack_cancel(message, target, "signalled", cid)
                        continue
                    ack_cancel(message, target, "notFound", cid)
                continue

            if cmd == "attach":
                # The client presents a cid; the backend rehydrates from its own
                # file. Deliberately not the reverse - context_for splices
                # history into prompts, so client state must not decide what
                # enters a prompt.
                conv = runner.conversation(cid)
                record, load_error = runner.store.load_checked(cid)
                if not conv.record.get("exchanges") and record.get("exchanges"):
                    conv.record = record
                payload = {"event": "attached", "conversationId": cid,
                           "restored": bool(conv.record.get("exchanges")),
                           "generation": conv.record.get("generation", 0),
                           "title": conv.record.get("title", ""),
                           "exchanges": sessions.display_exchanges(conv.record),
                           "inContext": len(sessions.prompt_exchanges(conv.record))}
                if load_error:
                    payload["loadError"] = load_error
                if message.get("id") is not None:
                    payload["id"] = message["id"]
                emit(payload)
                continue

            if cmd == "sessions":
                payload = {"event": "sessions", "sessions": runner.store.list(),
                           "dir": str(runner.store.dir)}
                if message.get("id") is not None:
                    payload["id"] = message["id"]
                emit(payload)
                continue

            if cmd in ("forget", "reset"):
                # Idle tabs get immediate service; an active tab's command is
                # queued so it lands after the run it would otherwise race.
                if not runner.is_active(cid):
                    _session_command(runner, cmd, cid, message.get("id"))
                    continue
                commands.put(message)
                continue

            if cmd == "ask":
                with runner.state:
                    request_id = message.get("id")
                    ahead = len(runner.pending) + (1 if runner.active_id is not None else 0)
                    runner.pending[request_id] = cid
                    if ahead:
                        emit({"event": "queued", "id": request_id,
                              "conversationId": cid, "position": ahead})
            commands.put(message)
        commands.put(None)

    threading.Thread(target=reader, daemon=True).start()
    emit(ready_payload(runner, args.claude_bin, args.codex_bin, data_root))

    while True:
        message = commands.get()
        if message is None:
            return 0
        cmd = message.get("cmd")
        cid = cid_of(message)
        if cmd == "ping":
            payload = {"event": "pong"}
            if message.get("id") is not None:
                payload["id"] = message["id"]
            emit(payload)
        elif cmd == "probe":
            payload = ready_payload(runner, args.claude_bin, args.codex_bin, data_root)
            if message.get("id") is not None:
                payload["id"] = message["id"]
            emit(payload)
        elif cmd in ("forget", "reset"):
            _session_command(runner, cmd, cid, message.get("id"))
        elif cmd == "ask":
            request_id = message.get("id")
            conv = runner.conversation(cid)
            with runner.state:
                runner.pending.pop(request_id, None)
                if request_id in runner.cancelled:
                    # Settled while queued: its done(cancelled) already went out.
                    runner.cancelled.discard(request_id)
                    continue
                conv.cancel.clear()
                runner.active_id, runner.active_cid = request_id, cid
            try:
                question = str(message.get("question") or "").strip()
                started = time.monotonic()
                if not question:
                    runner.finish(conv, request_id,
                                  _failed_run("empty question", "invalid-request"),
                                  [], started, "")
                    continue
                try:
                    settings = build_settings(message.get("settings") or {})
                except duet.DuetError as exc:
                    runner.finish(conv, request_id,
                                  _failed_run(str(exc), "invalid-settings"),
                                  [], started, question)
                    continue
                asyncio.run(runner.ask(conv, request_id, question, settings))
            finally:
                with runner.state:
                    runner.active_id = runner.active_cid = None
        else:
            payload = {"event": "error", "code": "unknown-command",
                       "message": f"unknown cmd {cmd!r}"}
            if isinstance(message.get("id"), (int, str)):
                payload["id"] = message["id"]
            emit(payload)


def _failed_run(reason: str, code: str) -> RunState:
    run = RunState()
    run.fail(reason, code)
    return run


def _session_command(runner: Runner, cmd: str, cid: str, request_id: Any) -> None:
    if cmd == "forget":
        runner.store.forget(cid)
        runner.conversations.pop(cid, None)
        payload: dict[str, Any] = {"event": "forgotten", "conversationId": cid}
    else:
        conv = runner.conversation(cid)
        conv.record = runner.store.new_generation(cid)
        payload = {"event": "reset", "conversationId": cid,
                   "generation": conv.record["generation"]}
    if request_id is not None:
        payload["id"] = request_id
    emit(payload)


if __name__ == "__main__":
    sys.exit(main())
