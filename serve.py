#!/usr/bin/env python3
"""duet serve - JSONL backend for the VS Code extension.

The extension is a thin UI. All the substance - prompts, personas, context,
schema, the two CLIs, streaming - stays here in Python, already tested by
chat.py's pty suite. Reimplementing any of it in JavaScript would mean two
versions to keep honest.

Protocol: one JSON object per line, both directions.

in:   {"id": 1, "cmd": "ask", "question": "...", "settings": {...}}
      {"cmd": "cancel"}
      {"cmd": "ping"}
      {"cmd": "probe"}                      report which CLIs are available
      {"cmd": "attach",  "conversationId": "..."}   rehydrate a tab after reload
      {"cmd": "forget",  "conversationId": "..."}   delete a conversation for good
      {"cmd": "reset",   "conversationId": "..."}   new generation, keeps the record
      {"cmd": "sessions"}                   list stored conversations

out:  {"event": "ready",  "codex": "...", "claude": "..."}
      {"id": 1, "event": "start",   "calls": 5, "plan": "..."}
      {"id": 1, "event": "stage",   "stage": "Independent answer", "status": "..."}
      {"id": 1, "event": "delta",   "speaker": "Fable", "text": "..."}
      {"id": 1, "event": "message", "speaker": "Fable", "stage": "...",
                "text": "...", "items": [...], "cost": 0.18, "model": "...",
                "tokens": {...}, "narration": [...]}
      {"id": 1, "event": "done",    "calls": 5, "cost": 0.31, "seconds": 120}
      {"id": 1, "event": "error",   "message": "..."}
      {"event": "attached",  "conversationId": "...", "restored": true,
                             "generation": 2, "exchanges": [...], "inContext": 1}
      {"event": "reset",     "conversationId": "...", "generation": 3}
      {"event": "forgotten", "conversationId": "..."}
      {"event": "sessions",  "sessions": [...], "dir": "..."}

stdout carries protocol only. Diagnostics go to stderr.
"""

from __future__ import annotations

import asyncio
import json
import queue
import shutil
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import chat
import duet
import sessions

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


def _int(raw: dict[str, Any], key: str, default: int, *, low: int) -> int:
    """Read an int, defaulting only when it is actually absent.

    `int(raw.get("rounds") or 1)` looks harmless and silently turns an explicit 0
    into 1, so asking for no critique round bought two extra calls.
    """
    value = raw.get(key)
    if value is None or isinstance(value, bool):
        return default
    try:
        return max(low, int(value))
    except (TypeError, ValueError):
        return default


def _repo(raw: dict[str, Any], profile: str) -> Path:
    """The directory both speakers may read.

    Defaulting to the working directory reads as harmless and is not: the backend's
    working directory is wherever serve.py lives, so with no folder open in VS Code
    the software profile handed both CLIs duet's own source instead of the user's
    code, and said nothing. The extension refuses that case before sending; this is
    the half a client cannot talk its way past.

    General profile has no repository by design, and never puts repository content
    in a prompt, so falling back there is fine - it only decides which directory the
    two read-only CLIs are started in.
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
    profile = str(raw.get("profile") or "software")
    return chat.Settings(
        mode=str(raw.get("mode") or "parallel"),
        profile=profile,
        personas=raw.get("personas") is not False,
        rounds=_int(raw, "rounds", 1, low=0),
        turns=_int(raw, "turns", 6, low=1),
        first=str(raw.get("first") or "fable"),
        synthesizer=str(raw.get("synthesizer") or "none"),
        schema=bool(raw.get("schema")),
        repo=_repo(raw, profile),
        context_patterns=list(raw.get("context") or []),
        claude_model=str(raw.get("claudeModel") or ""),
        claude_effort=str(raw.get("claudeEffort") or ""),
        codex_model=str(raw.get("codexModel") or ""),
        codex_effort=str(raw.get("codexEffort") or ""),
        timeout=_int(raw, "timeout", 900, low=30),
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
# one ask
# ----------------------------------------------------------------------


@dataclass
class Conversation:
    """One tab. Everything here used to live on Runner and leak between tabs.

    The history leak was the visible one - a steak discussion feeding into the
    next question's context - but the cancel Event was worse: one tab's stop
    button killed another tab's in-flight run. Cost and call counts were shared
    too, so every tab showed the same cumulative spend.
    """

    cid: str
    cancel: threading.Event = field(default_factory=threading.Event)
    cost: float = 0.0
    calls: int = 0
    # The persisted record is the source of truth for what may enter a prompt.
    # Keeping it here rather than a separate in-memory list means the two cannot
    # drift, which is the bug class that makes "reset cleared it" untrue.
    record: dict[str, Any] = field(default_factory=dict)


class Runner:
    def __init__(self, *, fake: bool, claude_bin: str, codex_bin: str) -> None:
        self.fake = fake
        self.claude_bin = claude_bin
        self.codex_bin = codex_bin
        self.conversations: dict[str, Conversation] = {}
        self.store = sessions.SessionStore()
        # Guards active_id / active_cid / cancelled together. The reader thread and
        # the dispatch loop both touch them, and the ordering is what stops
        # cancel.clear() from swallowing a cancel that arrived while queued.
        self.state = threading.Lock()
        self.active_id: Any = None
        self.active_cid: str | None = None
        self.cancelled: set[Any] = set()

    def conversation(self, cid: str) -> Conversation:
        conv = self.conversations.get(cid)
        if conv is None:
            conv = Conversation(cid=cid, record=self.store.load(cid))
            self.conversations[cid] = conv
        return conv

    def is_active(self, cid: str) -> bool:
        with self.state:
            return self.active_cid == cid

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
        # Current generation only, and nothing the user cancelled - see
        # sessions.prompt_exchanges for why both exclusions exist.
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
        # cancel.clear() happens under self.state in dispatch(), before active_id is
        # published, so a cancel that arrived while this ask was still queued is
        # caught there rather than wiped here.
        fable, sol = make_speakers(settings, self.claude_bin, self.codex_bin)
        if not self.fake:
            for speaker in (fable, sol):
                try:
                    speaker.resolve()
                except duet.DuetError as exc:
                    self.emit_for(conv, {"id": request_id, "event": "error",
                                         "message": str(exc)})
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

        started = time.monotonic()
        collected: list[tuple[str, str]] = []
        context = self.context_for(conv, settings)
        try:
            if settings.mode == "dialogue":
                await self.dialogue(conv, request_id, question, settings, fable, sol, context, collected)
            else:
                await self.parallel(conv, request_id, question, settings, fable, sol, context, collected)
        except duet.DuetError as exc:
            self.emit_for(conv, {"id": request_id, "event": "error", "message": str(exc)})
        except Exception as exc:  # never take the server down with one bad ask
            log(f"ask failed: {type(exc).__name__}: {exc}")
            self.emit_for(conv, {"id": request_id, "event": "error",
                                 "message": f"{type(exc).__name__}: {exc}"})

        if collected:
            # Write through immediately: persisting only at the end of a run leaves
            # a crash window between mutating state and reaching disk. Interrupted
            # runs are stored and flagged, not dropped, so the visible record still
            # matches what the user saw before pressing Stop.
            conv.record = self.store.append(
                conv.cid, question, collected, interrupted=conv.cancel.is_set())
        self.emit_for(conv, {"id": request_id, "event": "done",
              "calls": conv.calls, "cost": round(conv.cost, 6),
              "seconds": round(time.monotonic() - started, 1),
              "interrupted": conv.cancel.is_set()})

    def emit_for(self, conv: Conversation, payload: dict[str, Any]) -> None:
        """Every message carries its conversation, so a tab can ignore other tabs."""
        emit({**payload, "conversationId": conv.cid})

    # ---- shared ----

    def report(self, conv: Conversation, request_id: Any, speaker: str, stage: str,
               res: chat.StreamResult, collected: list[tuple[str, str]]) -> bool:
        conv.calls += 1
        if res.error:
            self.emit_for(conv, {"id": request_id, "event": "error",
                                 "message": f"{speaker}: {res.error}", "speaker": speaker})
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
                      stream: bool) -> chat.StreamResult:
        def on_delta(text: str) -> None:
            if stream:
                self.emit_for(conv, {"id": request_id, "event": "delta",
                                     "speaker": speaker.name, "text": text})

        return await chat.stream_speaker(
            speaker, prompt, repo=settings.repo, timeout=settings.timeout,
            fake=self.fake, on_delta=on_delta, cancel=conv.cancel,
        )

    # ---- modes ----

    async def parallel(self, conv: Conversation, request_id: Any, question: str, settings: chat.Settings,
                       fable: duet.Speaker, sol: duet.Speaker, context: str,
                       collected: list[tuple[str, str]]) -> None:
        spec = duet.DEFAULT_SCHEMA if settings.schema else None
        prof = duet.PROFILES.get(settings.profile, duet.SOFTWARE)
        self.emit_for(conv, {"id": request_id, "event": "stage", "stage": "Independent answer",
              "status": "both answering independently"})

        results: dict[str, chat.StreamResult] = {}

        async def one(speaker: duet.Speaker, other: str) -> None:
            prompt = duet.opening_prompt(speaker, question, repo=settings.repo,
                                         other=other, spec=spec, context=context,
                                         profile=prof)
            # Both stream: the UI keeps a separate bubble per speaker, so two
            # simultaneous streams do not collide the way a terminal would.
            results[speaker.name] = await self.run_one(
                conv, speaker, prompt, settings, request_id=request_id, stream=True)

        await asyncio.gather(one(fable, "Sol"), one(sol, "Fable"))
        for name in ("Fable", "Sol"):
            if name in results:
                self.report(conv, request_id, name, "Independent answer", results[name], collected)
        if conv.cancel.is_set():
            return

        latest = {name: res.text for name, res in results.items()}
        for turn in range(1, settings.rounds + 1):
            self.emit_for(conv, {"id": request_id, "event": "stage", "stage": f"Exchange {turn}",
                  "status": f"exchange {turn} of {settings.rounds}"})
            results = {}

            async def one_ex(speaker: duet.Speaker, other: str, turn: int = turn) -> None:
                prompt = duet.exchange_prompt(
                    speaker, question, repo=settings.repo, other=other,
                    other_text=latest.get(other, ""), own_text=latest.get(speaker.name, ""),
                    turn=turn, final_turn=turn == settings.rounds, spec=spec, context=context,
                    profile=prof)
                results[speaker.name] = await self.run_one(
                    conv, speaker, prompt, settings, request_id=request_id, stream=True)

            await asyncio.gather(one_ex(fable, "Sol"), one_ex(sol, "Fable"))
            for name in ("Fable", "Sol"):
                if name in results:
                    self.report(conv, request_id, name, f"Exchange {turn}", results[name], collected)
            if conv.cancel.is_set():
                return
            latest = {name: res.text for name, res in results.items()}

        await self.synthesise(conv, request_id, question, settings, fable, sol, collected)

    async def dialogue(self, conv: Conversation, request_id: Any, question: str, settings: chat.Settings,
                       fable: duet.Speaker, sol: duet.Speaker, context: str,
                       collected: list[tuple[str, str]]) -> None:
        order = [fable, sol] if settings.first == "fable" else [sol, fable]
        history: list[tuple[str, str]] = []

        for turn in range(1, settings.turns + 1):
            if conv.cancel.is_set():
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
            res = await self.run_one(conv, speaker, prompt, settings,
                                     request_id=request_id, stream=True)
            if not self.report(conv, request_id, speaker.name, stage, res, collected):
                return
            history.append((speaker.name, res.text))

            tail = res.text.rstrip()[-40:]
            if duet.CONVERGED in tail or duet.IMPASSE in tail:
                marker = duet.CONVERGED if duet.CONVERGED in tail else duet.IMPASSE
                self.emit_for(conv, {"id": request_id, "event": "stage", "stage": "ended",
                      "status": f"{speaker.name} called {marker}"})
                break

        await self.synthesise(conv, request_id, question, settings, fable, sol, collected)

    async def synthesise(self, conv: Conversation, request_id: Any, question: str, settings: chat.Settings,
                         fable: duet.Speaker, sol: duet.Speaker,
                         collected: list[tuple[str, str]]) -> None:
        if settings.synthesizer == "none" or conv.cancel.is_set() or not collected:
            return
        speaker = fable if settings.synthesizer == "claude" else sol
        transcript = "\n\n".join(f"## {who}\n\n{text}" for who, text in collected)
        self.emit_for(conv, {"id": request_id, "event": "stage", "stage": "Synthesis",
              "status": f"{speaker.name} writing the synthesis", "speaker": speaker.name})
        res = await self.run_one(
            conv, speaker,
            duet.synthesis_prompt(question, transcript, synthesizer=speaker.name),
            settings, request_id=request_id, stream=True)
        self.report(conv, request_id, speaker.name, "Synthesis", res, [])


# ----------------------------------------------------------------------
# loop
# ----------------------------------------------------------------------


def probe(claude_bin: str, codex_bin: str) -> dict[str, Any]:
    def find(name: str, fallback: str) -> str:
        return shutil.which(name) or (str(Path(name).resolve()) if Path(name).is_file() else fallback)

    codex = codex_bin or duet.find_codex(None)
    return {
        "event": "ready",
        "claude": find(claude_bin or "claude", ""),
        "codex": find(codex, ""),
        "cwd": str(Path.cwd()),
        "runsDir": str(duet.DEFAULT_OUT),
        "syncWarning": duet.sync_warning(duet.DEFAULT_OUT) or "",
    }


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="serve.py", description="JSONL backend for the duet VS Code extension")
    parser.add_argument("--fake", action="store_true", help="canned answers, zero calls")
    parser.add_argument("--claude-bin", default="")
    parser.add_argument("--codex-bin", default="")
    args = parser.parse_args(argv)

    runner = Runner(fake=args.fake, claude_bin=args.claude_bin, codex_bin=args.codex_bin)
    commands: queue.Queue = queue.Queue()
    DEFAULT_CID = "default"

    def cid_of(message: dict[str, Any]) -> str:
        return str(message.get("conversationId") or DEFAULT_CID)

    def reader() -> None:
        """Reads stdin. Cancel and idle reset land here so they do not wait on a run.

        The ordering with dispatch() matters: a cancel for a request that is still
        queued goes into runner.cancelled, which dispatch checks *before* clearing
        the conversation's Event. Handle it the other way round and an early cancel
        is silently swallowed.
        """
        for raw in sys.stdin:
            raw = raw.strip()
            if not raw:
                continue
            try:
                message = json.loads(raw)
            except json.JSONDecodeError:
                emit({"event": "error", "message": f"bad JSON: {raw[:120]}"})
                continue
            cmd = message.get("cmd")
            cid = cid_of(message)

            if cmd == "cancel":
                target = message.get("id")
                with runner.state:
                    if target is not None and target != runner.active_id:
                        # Not running yet: drop it when its turn comes. Keyed by
                        # request id, not conversation, so cancelling one queued ask
                        # does not poison that tab's later requests.
                        runner.cancelled.add(target)
                        emit({"event": "cancelled", "id": target, "conversationId": cid})
                        continue
                    if runner.active_cid == cid:
                        runner.conversation(cid).cancel.set()
                continue

            if cmd == "attach":
                # The client presents a cid; the backend rehydrates from its own
                # file. Deliberately not the reverse - context_for splices history
                # into prompts, so letting client state decide what enters a prompt
                # would let a reloaded tab resurrect exchanges a reset retired.
                conv = runner.conversation(cid)
                record = conv.record or {}
                emit({"event": "attached", "conversationId": cid,
                      "restored": bool(record.get("exchanges")),
                      "generation": record.get("generation", 0),
                      "title": record.get("title", ""),
                      "exchanges": sessions.display_exchanges(record),
                      "inContext": len(sessions.prompt_exchanges(record))})
                continue

            if cmd == "forget":
                # Closing a tab for good, unlike reset which only draws a boundary.
                if not runner.is_active(cid):
                    runner.store.forget(cid)
                    runner.conversations.pop(cid, None)
                    emit({"event": "forgotten", "conversationId": cid})
                    continue
                commands.put(message)
                continue

            if cmd == "sessions":
                emit({"event": "sessions", "sessions": runner.store.list(),
                      "dir": str(runner.store.dir)})
                continue

            if cmd == "reset":
                # An idle tab's reset touches only its own history, which no running
                # ask reads. Make it immediate rather than making the user wait out
                # another tab's ten-minute run.
                if not runner.is_active(cid):
                    conv = runner.conversation(cid)
                    conv.record = runner.store.new_generation(cid)
                    emit({"event": "reset", "conversationId": cid,
                          "generation": conv.record["generation"]})
                    continue
                commands.put(message)   # active: keep it ordered after the run
                continue

            if cmd == "ask":
                depth = commands.qsize()
                if depth or runner.active_id is not None:
                    emit({"event": "queued", "id": message.get("id"),
                          "conversationId": cid, "position": depth + 1})
            commands.put(message)
        commands.put(None)

    threading.Thread(target=reader, daemon=True).start()
    emit(probe(args.claude_bin, args.codex_bin) | {"fake": args.fake})

    while True:
        message = commands.get()
        if message is None:
            return 0
        cmd = message.get("cmd")
        cid = cid_of(message)
        if cmd == "ping":
            emit({"event": "pong"})
        elif cmd == "probe":
            emit(probe(args.claude_bin, args.codex_bin) | {"fake": args.fake})
        elif cmd == "forget":
            runner.store.forget(cid)
            runner.conversations.pop(cid, None)
            emit({"event": "forgotten", "conversationId": cid})
        elif cmd == "reset":
            conv = runner.conversation(cid)
            conv.record = runner.store.new_generation(cid)
            emit({"event": "reset", "conversationId": cid,
                  "generation": conv.record["generation"]})
        elif cmd == "ask":
            question = str(message.get("question") or "").strip()
            request_id = message.get("id")
            if not question:
                emit({"id": request_id, "conversationId": cid,
                      "event": "error", "message": "empty question"})
                continue
            conv = runner.conversation(cid)
            with runner.state:
                if request_id in runner.cancelled:
                    runner.cancelled.discard(request_id)
                    emit({"id": request_id, "conversationId": cid, "event": "done",
                          "calls": conv.calls, "cost": round(conv.cost, 6),
                          "seconds": 0, "interrupted": True})
                    continue
                conv.cancel.clear()
                runner.active_id, runner.active_cid = request_id, cid
            try:
                try:
                    settings = build_settings(message.get("settings") or {})
                except duet.DuetError as exc:
                    # A rejected setting must not take the backend down with it:
                    # build_settings sits outside runner.ask's own error handling.
                    emit({"id": request_id, "conversationId": cid,
                          "event": "error", "message": str(exc)})
                    continue
                asyncio.run(runner.ask(conv, request_id, question, settings))
            finally:
                with runner.state:
                    runner.active_id = runner.active_cid = None
        else:
            emit({"event": "error", "message": f"unknown cmd {cmd!r}"})


if __name__ == "__main__":
    sys.exit(main())
