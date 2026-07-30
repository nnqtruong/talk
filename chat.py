#!/usr/bin/env python3
"""duet chat - an interactive chat box for talking to Fable and Sol together.

Modelled on the Claude Code / Codex TUI: a pinned input box at the bottom, output
scrolling above it, slash commands, input history, and Ctrl-C to interrupt a run
without killing the session.

Deliberately *not* a full-screen app. It uses an ANSI scroll region so your
terminal scrollback, selection and copy/paste keep working - the same choice
Claude Code makes.

Streaming reality, verified against claude 2.1.220 and codex-cli 0.146.0: Claude
emits token deltas, Codex sends its message in one piece. So in dialogue mode
Fable types out live and Sol lands complete. That asymmetry is shown honestly
rather than hidden behind a fake typewriter.

Standard library only.

    python3 chat.py --fake      # canned answers, zero calls
    python3 chat.py             # real
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import queue
import re
import select
import shutil
import signal
import sys
import threading
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import duet

# ----------------------------------------------------------------------
# ansi
# ----------------------------------------------------------------------

ESC = "\x1b"
RESET = f"{ESC}[0m"
DIM = f"{ESC}[2m"
BOLD = f"{ESC}[1m"
FABLE_C = f"{ESC}[38;5;175m"
SOL_C = f"{ESC}[38;5;108m"
USER_C = f"{ESC}[38;5;110m"
WARN_C = f"{ESC}[38;5;179m"
ERR_C = f"{ESC}[38;5;167m"
RULE_C = f"{ESC}[38;5;240m"

BOX_HEIGHT = 4
MARK = "duet"  # placeholder for a logo
_SGR = re.compile(rf"{ESC}\[[0-9;]*m")
# One key or one escape sequence, for parsing a burst of input.
_KEYSEQ = re.compile(rf"{ESC}\[[0-9;]*[A-Za-z~]|{ESC}O[A-Za-z]")


def plain(text: str) -> str:
    return _SGR.sub("", text)


# ----------------------------------------------------------------------
# session state
# ----------------------------------------------------------------------


@dataclass
class Settings:
    mode: str = "parallel"
    profile: str = "software"
    personas: bool = True
    rounds: int = 1
    turns: int = 6
    first: str = "fable"
    synthesizer: str = "none"
    schema: bool = False
    repo: Path = field(default_factory=Path.cwd)
    context_patterns: list[str] = field(default_factory=list)
    claude_model: str = ""
    claude_effort: str = ""
    codex_model: str = ""
    codex_effort: str = ""
    timeout: int = 900

    def summary(self) -> str:
        bits = [self.mode, self.profile,
                f"{self.turns}t" if self.mode == "dialogue" else f"{self.rounds}r"]
        if not self.personas:
            bits.append("no-personas")
        bits.append(f"F:{self.claude_model or 'cfg'}/{self.claude_effort or 'cfg'}")
        bits.append(f"S:{self.codex_model or 'cfg'}/{self.codex_effort or 'cfg'}")
        if self.synthesizer != "none":
            bits.append(f"synth:{self.synthesizer}")
        if self.schema:
            bits.append("schema")
        return " · ".join(bits)


@dataclass
class Exchange:
    question: str
    replies: list[tuple[str, str, str]] = field(default_factory=list)
    synthesis: str = ""


# ----------------------------------------------------------------------
# screen: ANSI scroll region with a pinned input box
# ----------------------------------------------------------------------


def _raw_mode_modules() -> tuple[Any, Any]:
    """termios and tty, imported at use rather than at module scope.

    Only Screen.start/stop need them, and they do not exist on Windows. Importing
    them at the top meant serve.py - which imports this module for Settings,
    StreamResult and stream_speaker, none of which touch a terminal - could not be
    imported on Windows at all, so the VS Code backend died before printing
    anything. Deferring the import does not make the TUI work there; it stops the
    TUI's dependency from being everyone else's problem.
    """
    import termios
    import tty

    return termios, tty


class Screen:
    def __init__(self) -> None:
        self.rows, self.cols, self.region_bottom = 24, 80, 20
        self.out_col = 0
        self.status = ""
        self.buffer = ""
        self.cursor = 0
        self._saved: Any = None
        self._last_box = 0.0
        self._box_dirty = False
        self._pending = ""
        self.measure()

    def measure(self) -> None:
        size = shutil.get_terminal_size(fallback=(80, 24))
        self.cols = max(40, size.columns)
        self.rows = max(12, size.lines)
        self.region_bottom = self.rows - BOX_HEIGHT

    def start(self) -> None:
        self.measure()
        termios, tty = _raw_mode_modules()
        self._saved = termios.tcgetattr(sys.stdin.fileno())
        tty.setraw(sys.stdin.fileno())
        self.w(f"{ESC}[2J{ESC}[H")
        self.w(f"{ESC}[1;{self.region_bottom}r")
        self.w(f"{ESC}[{self.region_bottom};1H")
        self.out_col = 0

    def stop(self) -> None:
        self.w(f"{ESC}[r")
        self.w(f"{ESC}[{self.rows};1H\r\n")
        if self._saved is not None:
            termios, _ = _raw_mode_modules()
            termios.tcsetattr(sys.stdin.fileno(), termios.TCSADRAIN, self._saved)
            self._saved = None

    def w(self, text: str) -> None:
        sys.stdout.write(text)
        sys.stdout.flush()

    # ---- output ----

    def emit(self, text: str) -> None:
        """Append into the scrolling region, tracking the column ourselves.

        The terminal cursor cannot be queried cheaply, but the scroll region
        guarantees that after any write the cursor is on its last line - so only
        the column has to be tracked.
        """
        if not text:
            return
        self.w(f"{ESC}[{self.region_bottom};{self.out_col + 1}H")
        self.w(text.replace("\n", "\r\n"))
        for ch in plain(text):
            if ch in "\n\r":
                self.out_col = 0
            else:
                self.out_col += 1
                if self.out_col >= self.cols:
                    self.out_col = 0
        # Throttled: streaming arrives token by token, and redrawing the whole box
        # per token both flickers and floods the terminal.
        self.draw_box()

    def line(self, text: str = "") -> None:
        self.emit(text + "\n")

    def rule(self, label: str = "") -> None:
        width = max(4, self.cols - 2)
        if label:
            head = f"── {label} "
            self.line(f"{RULE_C}{head}{'─' * max(0, width - len(plain(head)))}{RESET}")
        else:
            self.line(f"{RULE_C}{'─' * width}{RESET}")

    def wrapped(self, text: str, prefix: str = "") -> None:
        width = max(20, self.cols - len(prefix) - 1)
        for para in text.split("\n"):
            if not para.strip():
                self.line(prefix.rstrip())
                continue
            current = ""
            for word in para.split(" "):
                if current and len(current) + 1 + len(word) > width:
                    self.line(prefix + current)
                    current = word
                else:
                    current = f"{current} {word}".strip()
            if current:
                self.line(prefix + current)

    # ---- input box ----

    def set_status(self, text: str) -> None:
        self.status = text
        self.draw_box()

    def draw_box(self, *, force: bool = False, interval: float = 0.06) -> None:
        """Redraw the pinned box, at most ~16x/sec unless forced.

        Without the throttle, one redraw per streamed token makes the box flicker
        and buries the actual output in escape sequences.
        """
        now = time.monotonic()
        if not force and now - self._last_box < interval:
            self._box_dirty = True
            return
        self._last_box = now
        self._box_dirty = False
        self._paint_box()

    def _paint_box(self) -> None:
        top = self.rows - BOX_HEIGHT + 1
        inner = self.cols - 2
        left = self.status[: max(0, inner - len(MARK) - 3)]
        pad = " " * max(1, inner - len(left) - len(MARK) - 2)
        avail = inner - 3
        shown = self.buffer[-avail:] if len(self.buffer) > avail else self.buffer
        cursor_col = 4 + min(self.cursor, len(shown))

        lines = [
            f"{DIM} {left}{pad}{MARK} {RESET}",
            f"{RULE_C}╭{'─' * inner}╮{RESET}",
            f"{RULE_C}│{RESET} {USER_C}>{RESET} {shown}{' ' * max(0, avail - len(shown))}{RULE_C}│{RESET}",
            f"{RULE_C}╰{'─' * inner}╯{RESET}",
        ]
        for index, content in enumerate(lines):
            self.w(f"{ESC}[{top + index};1H{ESC}[2K{content}")
        self.w(f"{ESC}[{top + 2};{cursor_col}H")

    def park(self) -> None:
        self.w(f"{ESC}[{self.region_bottom};{self.out_col + 1}H")

    # ---- keys ----

    def _fill(self, timeout: float | None) -> bool:
        """Pull whatever is available straight off the fd into our own buffer.

        Reading via buffered sys.stdin here would be a trap: read(1) slurps the
        rest of the burst into Python's userspace buffer, after which select() on
        the fd reports "nothing to read" and every remaining keystroke is lost.
        """
        if self._pending:
            return True
        fd = sys.stdin.fileno()
        ready, _, _ = select.select([fd], [], [], timeout)
        if not ready:
            return False
        try:
            data = os.read(fd, 4096)
        except OSError:
            return False
        if not data:
            self._pending += "\x04"  # EOF
            return True
        self._pending += data.decode("utf-8", "replace")
        return True

    def read_key(self, timeout: float | None = None) -> str | None:
        if not self._pending and not self._fill(timeout):
            return None
        first = self._pending[0]
        if first != ESC:
            self._pending = self._pending[1:]
            return first
        match = _KEYSEQ.match(self._pending)
        if match:
            self._pending = self._pending[match.end():]
            return match.group(0)
        # A lone ESC so far: give the rest of the sequence a moment to arrive.
        if len(self._pending) == 1 and self._fill(0.02) and len(self._pending) > 1:
            match = _KEYSEQ.match(self._pending)
            if match:
                self._pending = self._pending[match.end():]
                return match.group(0)
        self._pending = self._pending[1:]
        return ESC


# ----------------------------------------------------------------------
# streaming one speaker
# ----------------------------------------------------------------------


@dataclass
class StreamResult:
    text: str = ""
    cost_usd: float | None = None
    model: str = ""
    tokens: dict[str, Any] | None = None
    thread_id: str = ""
    error: str = ""
    # Why the run ended abnormally: "" (it didn't, or the provider failed),
    # "cancelled" (the user asked), "aborted" (duet wound this speaker down
    # because a sibling failed). Kept distinct from `error` so an internal
    # teardown can never masquerade as a user cancellation - see #2.
    cause: str = ""
    # Codex emits several agent_message items per turn: narration first ("I'll
    # inspect the repository..."), then the real answer. Kept separate so they can
    # be rendered distinctly instead of glued into one run-on paragraph.
    items: list[str] = field(default_factory=list)


async def stream_speaker(
    speaker: duet.Speaker,
    prompt: str,
    *,
    repo: Path,
    timeout: int,
    fake: bool,
    on_delta: Callable[[str], None],
    cancel: threading.Event,
    abort: threading.Event | None = None,
) -> StreamResult:
    """Run one speaker. `cancel` is the user's stop; `abort` is duet's own
    "the sibling failed, wind this one down" signal. They terminate the process
    identically but record different causes - conflating them is the ambiguity
    issue #2 exists to remove."""
    result = StreamResult()

    if fake:
        # Test hooks, active only in --fake mode: a prompt containing
        # [[fail:Name]] makes that speaker fail like a provider error, and
        # [[slow:Name]] makes it idle long enough to be cancelled or aborted.
        # This is how the protocol suite exercises failure paths with zero calls.
        if f"[[fail:{speaker.name}]]" in prompt:
            await asyncio.sleep(0.05)
            result.error = "injected provider failure (fake)"
            return result
        if f"[[slow:{speaker.name}]]" in prompt:
            for _ in range(600):
                if cancel.is_set():
                    result.error, result.cause = "interrupted", "cancelled"
                    return result
                if abort is not None and abort.is_set():
                    result.error, result.cause = "wound down: the other speaker failed", "aborted"
                    return result
                await asyncio.sleep(0.05)
        body = duet._canned(speaker, prompt)
        for chunk in re.findall(r"\S+\s*", body):
            if cancel.is_set():
                result.error, result.cause = "interrupted", "cancelled"
                return result
            if abort is not None and abort.is_set():
                result.error, result.cause = "wound down: the other speaker failed", "aborted"
                return result
            on_delta(chunk)
            await asyncio.sleep(0.004)
        result.text, result.model = body, "fake"
        return result

    argv = speaker.stream_command(cwd=repo)
    env = duet.subscription_env()
    try:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(repo),
            env=env,
        )
    except OSError as exc:
        result.error = f"cannot start {speaker.kind}: {exc}"
        return result

    pieces: list[str] = []

    async def pump() -> None:
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(prompt.encode())
        await proc.stdin.drain()
        proc.stdin.close()
        while True:
            raw = await proc.stdout.readline()
            if not raw:
                return
            line = raw.decode("utf-8", "replace").strip()
            if not line.startswith("{"):
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            _consume(event, speaker.kind, pieces, result, on_delta)

    task = asyncio.ensure_future(pump())
    deadline = time.monotonic() + timeout
    while not task.done():
        if cancel.is_set():
            task.cancel()
            _kill(proc)
            result.error, result.cause = "interrupted", "cancelled"
            return result
        if abort is not None and abort.is_set():
            task.cancel()
            _kill(proc)
            result.error, result.cause = "wound down: the other speaker failed", "aborted"
            return result
        if time.monotonic() > deadline:
            task.cancel()
            _kill(proc)
            result.error = f"timed out after {timeout}s"
            return result
        await asyncio.sleep(0.04)

    try:
        await task
    except asyncio.CancelledError:
        pass
    await proc.wait()

    stderr = ""
    if proc.stderr is not None:
        stderr = (await proc.stderr.read()).decode("utf-8", "replace")
    if not result.text:
        result.text = "".join(pieces).strip()
    if not result.text and not result.error:
        result.error = (stderr or "no output").strip()[-400:]
    return result


def _kill(proc: Any) -> None:
    try:
        proc.kill()
    except (ProcessLookupError, OSError):
        pass


def _consume(
    event: dict[str, Any],
    kind: str,
    pieces: list[str],
    result: StreamResult,
    on_delta: Callable[[str], None],
) -> None:
    """Fold one JSONL event in. Shapes verified against both CLIs."""
    etype = event.get("type")

    if kind == "claude":
        if etype == "stream_event":
            inner = event.get("event") or {}
            if inner.get("type") == "content_block_delta":
                text = (inner.get("delta") or {}).get("text")
                if isinstance(text, str) and text:
                    pieces.append(text)
                    on_delta(text)
        elif etype == "result":
            final = event.get("result")
            if isinstance(final, str) and final.strip():
                result.text = final.strip()
            cost = event.get("total_cost_usd")
            if isinstance(cost, (int, float)):
                result.cost_usd = float(cost)
            usage = event.get("modelUsage")
            if isinstance(usage, dict) and usage:
                result.model = ", ".join(sorted(usage))
            if event.get("is_error"):
                # On failure the CLI puts the real reason in the result string
                # ("Invalid API key · Please run /login", "Claude AI usage limit
                # reached|...") while subtype often still says "success". The
                # string is the error; the subtype is nearly noise.
                reason = final.strip() if isinstance(final, str) else ""
                subtype = str(event.get("subtype") or "")
                result.error = (
                    reason
                    or (subtype if subtype and subtype != "success" else "")
                    or "claude reported an error"
                )
                result.text = ""  # never pass the failure banner off as the answer
        return

    # codex sends no token deltas; the message arrives whole
    if etype == "thread.started":
        result.thread_id = str(event.get("thread_id") or "")
    elif etype == "item.completed":
        item = event.get("item") or {}
        if item.get("type") == "agent_message":
            text = item.get("text")
            if isinstance(text, str) and text.strip():
                # Separate the items, or "...context." and "`rg` isn't installed"
                # end up as one sentence.
                separator = "\n\n" if pieces else ""
                pieces.append(separator + text.strip())
                result.items.append(text.strip())
                on_delta(separator + text.strip())
    elif etype == "turn.completed":
        usage = event.get("usage")
        if isinstance(usage, dict):
            result.tokens = usage
    elif etype in ("turn.failed", "error"):
        result.error = json.dumps(event)[:300]


# ----------------------------------------------------------------------
# the chat
# ----------------------------------------------------------------------

HELP = """Ask anything; Fable (Claude Code) and Sol (Codex) both answer.

  /mode parallel|dialogue   how they talk               (now: {mode})
  /profile software|general code question or anything   (now: {profile})
  /persona on|off           the two lenses              (now: {personas})
  /rounds N                 parallel: critique rounds   (now: {rounds})
  /turns N                  dialogue: total turns       (now: {turns})
  /first fable|sol          dialogue: who opens         (now: {first})
  /synth claude|codex|none  who writes a synthesis      (now: {synth})
  /schema on|off            structured JSON block       (now: {schema})
  /model NAME               Fable's model   ( /model sol NAME for Sol )
  /effort LEVEL             Fable's effort  ( /effort sol LEVEL for Sol )
  /repo PATH                directory both may read     (now: {repo})
  /context FILE             a file both receive verbatim
  /status  /save  /clear  /quit

  Ctrl-C interrupts a running answer   Up/Down input history   Ctrl-D quits"""


class Chat:
    pending_note = "working"

    def __init__(self, settings: Settings, *, fake: bool) -> None:
        self.s = settings
        self.fake = fake
        self.screen = Screen()
        self.history: list[str] = []
        self.hist_index = 0
        self.exchanges: list[Exchange] = []
        self.spend = 0.0
        self.calls = 0
        self.cancel = threading.Event()
        self.typed_ahead = ""
        self.eof_ahead = False
        self.fable = duet.Speaker(
            "Fable", "claude", "claude", settings.claude_model,
            duet.load_persona("fable", duet.PROFILES[settings.profile].fable_persona,
                              enabled=settings.personas, profile=settings.profile),
            settings.claude_effort,
        )
        self.sol = duet.Speaker(
            "Sol", "codex", duet.find_codex(None), settings.codex_model,
            duet.load_persona("sol", duet.PROFILES[settings.profile].sol_persona,
                              enabled=settings.personas, profile=settings.profile),
            settings.codex_effort,
        )

    # ---- helpers ----

    def refresh_speakers(self) -> None:
        self.fable.model, self.fable.effort = self.s.claude_model, self.s.claude_effort
        self.sol.model, self.sol.effort = self.s.codex_model, self.s.codex_effort
        prof = duet.PROFILES[self.s.profile]
        self.fable.persona = duet.load_persona(
            "fable", prof.fable_persona, enabled=self.s.personas, profile=prof.name)
        self.sol.persona = duet.load_persona(
            "sol", prof.sol_persona, enabled=self.s.personas, profile=prof.name)

    def idle_status(self) -> str:
        cost = f" · ${self.spend:.4f}" if self.spend else ""
        return f"{self.s.summary()} · {self.calls} calls{cost}"

    def context_block(self) -> str:
        try:
            return duet.load_context(self.s.context_patterns, None, self.s.repo).block(
                duet.PROFILES[self.s.profile])
        except duet.DuetError as exc:
            self.warn(str(exc).splitlines()[0])
            return ""

    def history_block(self) -> str:
        if not self.exchanges:
            return ""
        parts = [
            "## Earlier in this conversation",
            "",
            "The human asked these before, and you were both present for all of it.",
            "",
        ]
        for exchange in self.exchanges[-3:]:
            parts += [f"**Human:** {exchange.question}", ""]
            for _, who, text in exchange.replies:
                body = text if len(text) < 1200 else text[:1200] + " [...]"
                parts += [f"**{who}:** {body}", ""]
        return "\n".join(parts)

    def warn(self, text: str) -> None:
        self.screen.line(f"{WARN_C}! {text}{RESET}")

    def error(self, text: str) -> None:
        self.screen.line(f"{ERR_C}x {text}{RESET}")

    def note(self, text: str) -> None:
        self.screen.line(f"{DIM}{text}{RESET}")

    # ---- lifecycle ----

    def banner(self) -> None:
        mode = "FAKE MODE - canned answers, nothing invoked" if self.fake else \
               "your Claude and ChatGPT subscriptions - no API key"
        self.screen.line(f"{BOLD}[{MARK}]{RESET}{DIM}  Fable (Claude Code) + Sol (Codex){RESET}")
        self.screen.line(f"{DIM}  {mode}{RESET}")
        self.screen.line(f"{DIM}  /help for commands, /quit to leave{RESET}")
        self.screen.line()
        warning = duet.context_asymmetry(self.s.repo)
        if warning:
            self.warn(warning.splitlines()[0].strip())
            self.screen.line()

    def run(self) -> int:
        self.screen.start()
        signal.signal(signal.SIGINT, signal.SIG_IGN)
        try:
            self.banner()
            self.screen.set_status(self.idle_status())
            while True:
                queued = self.take_queued_line()
                if queued is not None:
                    text = queued
                    if text.strip():
                        self.screen.line(f"{USER_C}> {text}{RESET}{DIM}  (typed while busy){RESET}")
                elif self.eof_ahead:
                    break
                else:
                    text = self.read_line()
                    if text is None:
                        break
                text = text.strip()
                if not text:
                    continue
                self.history.append(text)
                self.hist_index = len(self.history)
                if text.startswith("/"):
                    if self.command(text) is False:
                        break
                else:
                    self.ask(text)
                self.screen.set_status(self.idle_status())
        finally:
            self.screen.stop()
        return 0

    def read_line(self) -> str | None:
        self.screen.buffer, self.screen.cursor = "", 0
        self.screen.draw_box(force=True)
        while True:
            key = self.screen.read_key(0.3)
            if key is None:
                before = (self.screen.rows, self.screen.cols)
                self.screen.measure()
                resized = (self.screen.rows, self.screen.cols) != before
                if resized:
                    self.screen.w(f"{ESC}[1;{self.screen.region_bottom}r")
                # Idle: only repaint if something actually changed, otherwise the
                # terminal is flooded with redraws while nothing happens.
                if resized or self.screen._box_dirty:
                    self.screen.draw_box(force=True)
                continue
            if key in ("\r", "\n"):
                value = self.screen.buffer
                self.screen.buffer, self.screen.cursor = "", 0
                self.screen.park()
                self.screen.line(f"{USER_C}> {value}{RESET}")
                return value
            if key == "\x04":
                return None
            if key == "\x03":
                self.screen.buffer, self.screen.cursor = "", 0
            elif key in ("\x7f", "\b"):
                if self.screen.cursor > 0:
                    buf = self.screen.buffer
                    self.screen.buffer = buf[: self.screen.cursor - 1] + buf[self.screen.cursor:]
                    self.screen.cursor -= 1
            elif key == "\x15":
                self.screen.buffer, self.screen.cursor = "", 0
            elif key == f"{ESC}[A":
                if self.history and self.hist_index > 0:
                    self.hist_index -= 1
                    self.screen.buffer = self.history[self.hist_index]
                    self.screen.cursor = len(self.screen.buffer)
            elif key == f"{ESC}[B":
                if self.hist_index < len(self.history) - 1:
                    self.hist_index += 1
                    self.screen.buffer = self.history[self.hist_index]
                else:
                    self.hist_index = len(self.history)
                    self.screen.buffer = ""
                self.screen.cursor = len(self.screen.buffer)
            elif key == f"{ESC}[C":
                self.screen.cursor = min(len(self.screen.buffer), self.screen.cursor + 1)
            elif key == f"{ESC}[D":
                self.screen.cursor = max(0, self.screen.cursor - 1)
            elif key.startswith(ESC):
                pass
            elif key.isprintable():
                buf = self.screen.buffer
                self.screen.buffer = buf[: self.screen.cursor] + key + buf[self.screen.cursor:]
                self.screen.cursor += len(key)
            self.screen.draw_box(force=True)

    # ---- slash commands ----

    def command(self, raw: str) -> bool | None:
        parts = raw.split()
        name, args = parts[0][1:].lower(), parts[1:]

        def need(count: int, usage: str) -> bool:
            if len(args) < count:
                self.error(f"usage: /{name} {usage}")
                return False
            return True

        if name in ("quit", "exit", "q"):
            return False
        if name in ("help", "h", "?"):
            for line in HELP.format(
                mode=self.s.mode, profile=self.s.profile,
                personas="on" if self.s.personas else "off",
                rounds=self.s.rounds, turns=self.s.turns,
                first=self.s.first, synth=self.s.synthesizer,
                schema="on" if self.s.schema else "off", repo=self.s.repo,
            ).split("\n"):
                self.note("  " + line)
            self.screen.line()
        elif name == "mode":
            if need(1, "parallel|dialogue"):
                if args[0] in ("parallel", "dialogue"):
                    self.s.mode = args[0]
                    self.note(f"  mode = {args[0]}")
                else:
                    self.error("mode must be parallel or dialogue")
        elif name in ("rounds", "turns"):
            if need(1, "N"):
                try:
                    value = int(args[0])
                except ValueError:
                    self.error("not a number")
                    return None
                if name == "rounds" and value >= 0:
                    self.s.rounds = value
                elif name == "turns" and value >= 1:
                    self.s.turns = value
                else:
                    self.error("out of range")
                    return None
                self.note(f"  {name} = {value}")
        elif name == "first":
            if need(1, "fable|sol") and args[0] in ("fable", "sol"):
                self.s.first = args[0]
                self.note(f"  first = {args[0]}")
        elif name in ("synth", "synthesizer"):
            if need(1, "claude|codex|none") and args[0] in ("claude", "codex", "none"):
                self.s.synthesizer = args[0]
                self.note(f"  synthesizer = {args[0]}")
        elif name == "profile":
            if need(1, "software|general"):
                if args[0] in duet.PROFILES:
                    self.s.profile = args[0]
                    self.refresh_speakers()
                    self.note(f"  profile = {args[0]}"
                              + ("  (no repo, no code vocabulary)" if args[0] == "general" else ""))
                else:
                    self.error(f"profile must be one of {', '.join(sorted(duet.PROFILES))}")
        elif name in ("persona", "personas"):
            if need(1, "on|off"):
                self.s.personas = args[0] in ("on", "true", "yes", "1")
                self.refresh_speakers()
                self.note(f"  personas = {'on' if self.s.personas else 'off'}"
                          + ("" if self.s.personas else "  (both get identical prompts)"))
        elif name == "schema":
            if need(1, "on|off"):
                self.s.schema = args[0] in ("on", "true", "yes", "1")
                self.note(f"  schema = {'on' if self.s.schema else 'off'}")
        elif name == "model":
            if need(1, "[sol] NAME"):
                if args[0] == "sol":
                    if need(2, "sol NAME"):
                        self.s.codex_model = args[1]
                        self.note(f"  Sol model = {args[1]}")
                else:
                    self.s.claude_model = args[0]
                    self.note(f"  Fable model = {args[0]}")
                self.refresh_speakers()
        elif name == "effort":
            levels = ("low", "medium", "high", "xhigh", "max")
            if need(1, "[sol] LEVEL"):
                if args[0] == "sol":
                    if need(2, "sol LEVEL"):
                        self.s.codex_effort = args[1]
                        self.note(f"  Sol effort = {args[1]}")
                elif args[0] in levels:
                    self.s.claude_effort = args[0]
                    self.note(f"  Fable effort = {args[0]}")
                else:
                    self.error(f"effort must be one of {', '.join(levels)}")
                self.refresh_speakers()
        elif name == "repo":
            if need(1, "PATH"):
                path = Path(args[0]).expanduser().resolve()
                if path.is_dir():
                    self.s.repo = path
                    self.note(f"  repo = {path}")
                else:
                    self.error(f"not a directory: {path}")
        elif name == "context":
            if need(1, "FILE"):
                self.s.context_patterns.append(args[0])
                block = self.context_block()
                if block:
                    self.note(f"  context: {len(self.s.context_patterns)} file(s), {len(block):,} chars")
                else:
                    self.s.context_patterns.pop()
        elif name == "status":
            self.note(f"  {self.s.summary()}")
            self.note(f"  repo:    {self.s.repo}")
            self.note(f"  context: {', '.join(self.s.context_patterns) or 'none'}")
            self.note(f"  so far:  {len(self.exchanges)} question(s), {self.calls} call(s)")
            if self.spend:
                self.note(f"  reported ${self.spend:.4f} (notional; subscriptions are not billed per call)")
        elif name == "save":
            self.save()
        elif name == "clear":
            self.exchanges.clear()
            self.note("  conversation forgotten (settings kept)")
        else:
            self.error(f"unknown command /{name} - try /help")
        return None

    # ---- asking ----

    def ask(self, question: str) -> None:
        self.refresh_speakers()
        if not self.fake:
            for speaker in (self.fable, self.sol):
                try:
                    speaker.resolve()
                except duet.DuetError as exc:
                    self.error(str(exc).splitlines()[0])
                    return

        self.cancel.clear()
        exchange = Exchange(question=question)
        started = time.monotonic()
        try:
            if self.s.mode == "dialogue":
                self.run_dialogue(question, exchange)
            else:
                self.run_parallel(question, exchange)
        except duet.DuetError as exc:
            self.error(str(exc))
        if exchange.replies:
            self.exchanges.append(exchange)
        if self.cancel.is_set():
            self.warn("interrupted")
        self.note(f"  {time.monotonic() - started:.0f}s · {self.calls} call(s) this session")
        self.screen.line()

    def poll_keys(self) -> None:
        """Read anything typed while a run is in flight.

        Ctrl-C interrupts. Everything else is queued and replayed afterwards, so
        typing ahead during a long answer is not lost.
        """
        while True:
            key = self.screen.read_key(0)
            if key is None:
                return
            if key == "\x03":
                if not self.cancel.is_set():
                    self.cancel.set()
                    self.screen.set_status("interrupting...")
                continue
            if key in ("\r", "\n"):
                self.typed_ahead += "\n"
            elif key in ("\x7f", "\b"):
                self.typed_ahead = self.typed_ahead[:-1]
            elif key == "\x04":
                self.eof_ahead = True
            elif not key.startswith(ESC) and key.isprintable():
                self.typed_ahead += key

    def take_queued_line(self) -> str | None:
        """Next complete line that was typed during a run, if any."""
        if "\n" not in self.typed_ahead:
            return None
        line, self.typed_ahead = self.typed_ahead.split("\n", 1)
        return line

    def pump(self, factory: Callable[[Any], Any]) -> Any:
        """Run an async job on a worker thread while the UI stays responsive."""
        box: dict[str, Any] = {}
        out: queue.Queue = queue.Queue()

        def worker() -> None:
            loop = asyncio.new_event_loop()
            try:
                box["value"] = loop.run_until_complete(factory(out))
            except BaseException as exc:
                box["error"] = exc
            finally:
                loop.close()
                out.put(("__done__", None))

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()

        spin = "|/-\\"
        tick = 0
        last_spin = 0.0
        while True:
            # Poll input on every pass, not only when the queue drains. While a
            # fast stream is arriving the queue is never empty, and Ctrl-C would
            # otherwise go unnoticed until the run finished.
            self.poll_keys()
            try:
                kind, payload = out.get(timeout=0.05)
            except queue.Empty:
                now = time.monotonic()
                if now - last_spin > 0.12:
                    last_spin = now
                    tick += 1
                    self.screen.set_status(
                        f"{spin[tick % 4]} {self.pending_note}  ·  Ctrl-C interrupts"
                    )
                continue
            if kind == "__done__":
                break
            if kind == "emit":
                self.screen.emit(payload)
            elif kind == "status":
                self.pending_note = payload
        thread.join(timeout=2)
        self.screen.draw_box(force=True)
        if "error" in box:
            raise box["error"]
        return box.get("value")

    def _speaker_failed(self, results: dict[str, StreamResult]) -> bool:
        """True when a stage lost a speaker, which ends the question there.

        Carrying on with one side missing would relay whatever the failed CLI
        left behind - an error banner, or nothing - as that speaker's answer,
        and the other model would dutifully critique it.
        """
        if all(results.get(name) and not results[name].error for name in ("Fable", "Sol")):
            return False
        self.warn("stopping this question: a speaker failed, and the exchange "
                  "needs both sides")
        return True

    def run_parallel(self, question: str, exchange: Exchange) -> None:
        spec = duet.DEFAULT_SCHEMA if self.s.schema else None
        prof = duet.PROFILES[self.s.profile]
        context = "\n\n".join(x for x in (self.context_block(), self.history_block()) if x)

        def collect(prompts: dict[str, str], note: str) -> dict[str, StreamResult]:
            async def factory(out: Any) -> dict[str, StreamResult]:
                out.put(("status", note))
                done: dict[str, StreamResult] = {}

                async def one(speaker: duet.Speaker) -> None:
                    done[speaker.name] = await stream_speaker(
                        speaker, prompts[speaker.name], repo=self.s.repo,
                        timeout=self.s.timeout, fake=self.fake,
                        on_delta=lambda _t: None, cancel=self.cancel,
                    )
                    out.put(("status", f"{speaker.name} done, waiting for the other"))

                await asyncio.gather(one(self.fable), one(self.sol))
                return done

            return self.pump(factory) or {}

        results = collect(
            {
                "Fable": duet.opening_prompt(self.fable, question, repo=self.s.repo,
                                             other="Sol", spec=spec, context=context,
                                             profile=prof),
                "Sol": duet.opening_prompt(self.sol, question, repo=self.s.repo,
                                           other="Fable", spec=spec, context=context,
                                           profile=prof),
            },
            "both answering independently",
        )
        self.calls += 2
        for name in ("Fable", "Sol"):
            self.show(name, results.get(name), "Independent answer", exchange)
        if self.cancel.is_set() or self._speaker_failed(results):
            return
        latest = {name: (res.text if res else "") for name, res in results.items()}

        for turn in range(1, self.s.rounds + 1):
            prompts = {}
            for speaker, other in ((self.fable, "Sol"), (self.sol, "Fable")):
                prompts[speaker.name] = duet.exchange_prompt(
                    speaker, question, repo=self.s.repo, other=other,
                    other_text=latest.get(other, ""), own_text=latest.get(speaker.name, ""),
                    turn=turn, final_turn=turn == self.s.rounds, spec=spec, context=context,
                    profile=prof,
                )
            results = collect(prompts, f"exchange {turn} of {self.s.rounds}")
            self.calls += 2
            for name in ("Fable", "Sol"):
                self.show(name, results.get(name), f"Exchange {turn}", exchange)
            if self.cancel.is_set() or self._speaker_failed(results):
                return
            latest = {name: (res.text if res else "") for name, res in results.items()}

        self.maybe_synthesise(question, exchange)

    def run_dialogue(self, question: str, exchange: Exchange) -> None:
        context = "\n\n".join(x for x in (self.context_block(), self.history_block()) if x)
        order = [self.fable, self.sol] if self.s.first == "fable" else [self.sol, self.fable]
        history: list[tuple[str, str]] = []

        for turn in range(1, self.s.turns + 1):
            if self.cancel.is_set():
                return
            speaker, other = order[(turn - 1) % 2], order[turn % 2]
            colour = FABLE_C if speaker.kind == "claude" else SOL_C
            self.screen.rule(f"{speaker.name} · turn {turn}/{self.s.turns}")
            self.screen.emit("  " + colour)

            def factory(out: Any, speaker: duet.Speaker = speaker,
                        other: duet.Speaker = other, turn: int = turn) -> Any:
                async def job() -> StreamResult:
                    out.put(("status", f"{speaker.name} thinking, turn {turn}/{self.s.turns}"))
                    prompt = duet.dialogue_prompt(
                        speaker, question, repo=self.s.repo, other=other.name,
                        history=history, turn=turn, total=self.s.turns, context=context,
                        profile=duet.PROFILES[self.s.profile],
                    )
                    return await stream_speaker(
                        speaker, prompt, repo=self.s.repo, timeout=self.s.timeout,
                        fake=self.fake, on_delta=lambda t: out.put(("emit", t)),
                        cancel=self.cancel,
                    )
                return job()

            res = self.pump(factory)
            self.screen.emit(RESET)
            self.screen.line()
            self.calls += 1
            if res is None or res.error:
                self.error(f"{speaker.name}: {res.error if res else 'no result'}")
                return
            self.account(res)
            history.append((speaker.name, res.text))
            exchange.replies.append((f"Turn {turn}", speaker.name, res.text))

            tail = res.text.rstrip()[-40:]
            if duet.CONVERGED in tail or duet.IMPASSE in tail:
                marker = duet.CONVERGED if duet.CONVERGED in tail else duet.IMPASSE
                self.note(f"  {speaker.name} called {marker} - ending here")
                break

        self.maybe_synthesise(question, exchange)

    def maybe_synthesise(self, question: str, exchange: Exchange) -> None:
        if self.s.synthesizer == "none" or self.cancel.is_set() or not exchange.replies:
            return
        speaker = self.fable if self.s.synthesizer == "claude" else self.sol
        transcript = "\n\n".join(f"## {stage} - {who}\n\n{text}"
                                 for stage, who, text in exchange.replies)
        streams = speaker.kind == "claude"

        def factory(out: Any) -> Any:
            async def job() -> StreamResult:
                out.put(("status", f"{speaker.name} writing the synthesis"))
                return await stream_speaker(
                    speaker, duet.synthesis_prompt(question, transcript, synthesizer=speaker.name),
                    repo=self.s.repo, timeout=self.s.timeout, fake=self.fake,
                    on_delta=(lambda t: out.put(("emit", t))) if streams else (lambda _t: None),
                    cancel=self.cancel,
                )
            return job()

        self.screen.rule(f"Synthesis · {speaker.name}")
        colour = FABLE_C if speaker.kind == "claude" else SOL_C
        self.screen.emit("  " + colour)
        res = self.pump(factory)
        self.screen.emit(RESET)
        self.calls += 1
        if res is None or res.error:
            self.screen.line()
            self.error(f"{speaker.name}: {res.error if res else 'no result'}")
            return
        if not streams:
            self.screen.wrapped(res.text, prefix="  ")
        self.screen.line()
        exchange.synthesis = res.text
        self.account(res)

    def show(self, name: str, res: StreamResult | None, stage: str, exchange: Exchange) -> None:
        colour = FABLE_C if name == "Fable" else SOL_C
        self.screen.rule(f"{name} · {stage.lower()}")
        if res is None:
            self.error(f"{name}: nothing came back")
            return
        if res.error:
            self.error(f"{name}: {res.error}")
            return
        # Codex narrates before answering. Dim the narration so the answer stands
        # out, rather than running them together as one paragraph.
        if len(res.items) > 1:
            for note in res.items[:-1]:
                self.screen.emit(DIM)
                self.screen.wrapped(note, prefix="  · ")
                self.screen.emit(RESET)
            body = res.items[-1]
        else:
            body = res.text
        self.screen.emit(colour)
        self.screen.wrapped(body, prefix="  ")
        self.screen.emit(RESET)
        exchange.replies.append((stage, name, res.text))
        self.account(res)

    def account(self, res: StreamResult) -> None:
        if res.cost_usd:
            self.spend += res.cost_usd
        bits = [b for b in (res.model, f"${res.cost_usd:.4f}" if res.cost_usd else "") if b]
        if res.tokens and res.tokens.get("output_tokens"):
            bits.append(f"{res.tokens['output_tokens']} out tok")
        if bits:
            self.note("  " + " · ".join(bits))

    # ---- saving ----

    def save(self) -> None:
        if not self.exchanges:
            self.error("nothing to save yet")
            return
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        run_dir = duet.DEFAULT_OUT / f"{stamp}-chat-{duet.slugify(self.exchanges[0].question)}"
        run_dir.mkdir(parents=True, exist_ok=True)
        parts = [f"# duet chat - {stamp}", ""]
        for index, exchange in enumerate(self.exchanges, start=1):
            parts += [f"## {index}. {exchange.question}", ""]
            for stage, who, text in exchange.replies:
                parts += [f"### {stage} - {who}", "", text, ""]
            if exchange.synthesis:
                parts += ["### Synthesis", "", exchange.synthesis, ""]
        (run_dir / "chat.md").write_text("\n".join(parts), encoding="utf-8")
        self.note(f"  saved {run_dir / 'chat.md'}")


# ----------------------------------------------------------------------
# entry point
# ----------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="chat.py",
        description="Interactive chat with Fable (Claude Code) and Sol (Codex) together.",
    )
    parser.add_argument("--mode", default="parallel", choices=["parallel", "dialogue"])
    parser.add_argument("--profile", default="software", choices=sorted(duet.PROFILES))
    parser.add_argument("--no-personas", action="store_true")
    parser.add_argument("--rounds", type=int, default=1)
    parser.add_argument("--turns", type=int, default=6)
    parser.add_argument("--first", default="fable", choices=["fable", "sol"])
    parser.add_argument("--synthesizer", default="none", choices=["claude", "codex", "none"])
    parser.add_argument("--schema", action="store_true")
    parser.add_argument("--repo", default=".")
    parser.add_argument("--context", action="append", metavar="FILE")
    parser.add_argument("--claude-model", default="")
    parser.add_argument("--claude-effort", default="",
                        choices=["", "low", "medium", "high", "xhigh", "max"])
    parser.add_argument("--codex-model", default="")
    parser.add_argument("--codex-effort", default="")
    parser.add_argument("--timeout", type=int, default=900)
    parser.add_argument("--fake", action="store_true", help="canned answers, zero calls")
    parser.add_argument("--selftest", action="store_true",
                        help="exercise the internals without a terminal")
    return parser


def selftest() -> int:
    """Check the parts that do not need a TTY."""
    ok = True

    screen = Screen()
    screen.cols, screen.rows = 60, 20
    screen.region_bottom = 16
    screen.status = "parallel · 0 calls"
    screen.buffer = "hello"
    screen.cursor = 5
    box = []
    screen.w = lambda text: box.append(text)  # type: ignore[method-assign]
    screen.draw_box()
    drawn = plain("".join(box))
    for expect in ("duet", "hello", "╭", "╰"):
        if expect not in drawn:
            print(f"FAIL box missing {expect!r}")
            ok = False

    payloads = [
        ("claude", {"type": "stream_event", "event": {"type": "content_block_delta",
                                                      "delta": {"type": "text_delta", "text": "Hi"}}}, "Hi"),
        ("claude", {"type": "result", "subtype": "success", "result": "final text",
                    "total_cost_usd": 0.5, "modelUsage": {"claude-opus-5": {}}}, ""),
        ("codex", {"type": "item.completed", "item": {"type": "agent_message", "text": "whole msg"}}, "whole msg"),
        ("codex", {"type": "turn.completed", "usage": {"output_tokens": 5}}, ""),
        ("codex", {"type": "thread.started", "thread_id": "abc-123"}, ""),
        # The CLI's failure shape: is_error true, subtype still "success", and the
        # actual reason in the result string.
        ("claude", {"type": "result", "subtype": "success", "is_error": True,
                    "result": "Invalid API key · Please run /login"}, ""),
    ]
    for kind, event, expect_delta in payloads:
        pieces: list[str] = []
        got: list[str] = []
        res = StreamResult()
        _consume(event, kind, pieces, res, got.append)
        if expect_delta and expect_delta not in "".join(got):
            print(f"FAIL {kind} delta for {event['type']}")
            ok = False
    res = StreamResult()
    _consume(payloads[1][1], "claude", [], res, lambda _t: None)
    if res.text != "final text" or res.cost_usd != 0.5 or "opus" not in res.model:
        print("FAIL claude result event not folded in")
        ok = False
    res = StreamResult()
    _consume(payloads[3][1], "codex", [], res, lambda _t: None)
    if not res.tokens or res.tokens.get("output_tokens") != 5:
        print("FAIL codex usage not captured")
        ok = False
    res = StreamResult()
    _consume(payloads[4][1], "codex", [], res, lambda _t: None)
    if res.thread_id != "abc-123":
        print("FAIL codex thread id not captured")
        ok = False
    res = StreamResult()
    _consume(payloads[5][1], "claude", [], res, lambda _t: None)
    if res.error != "Invalid API key · Please run /login" or res.text:
        print("FAIL claude error result: reason not surfaced or banner kept as text")
        ok = False

    for kind in ("claude", "codex"):
        speaker = duet.Speaker("X", kind, "claude" if kind == "claude" else duet.find_codex(None))
        # The selftest checks argv *shape*; it must pass on machines (CI) where
        # neither CLI is installed, so resolution is stubbed.
        speaker.resolve = lambda kind=kind: f"/selftest/{kind}"  # type: ignore[method-assign]
        argv = speaker.stream_command(cwd=Path("/tmp"))
        needed = ["--output-format", "stream-json", "--include-partial-messages", "--verbose"] \
            if kind == "claude" else ["exec", "--json", "--sandbox", "read-only"]
        for flag in needed:
            if flag not in argv:
                print(f"FAIL {kind} stream_command missing {flag}")
                ok = False

    settings = Settings()
    chat = Chat(settings, fake=True)
    for command in ("/help", "/mode dialogue", "/turns 3", "/rounds 2", "/first sol",
                    "/synth claude", "/schema on", "/model opus", "/effort high",
                    "/model sol gpt-5.6-sol", "/effort sol high", "/status", "/clear",
                    "/nonsense", "/mode bogus", "/turns abc"):
        chat.screen.w = lambda text: None  # type: ignore[method-assign]
        try:
            chat.command(command)
        except Exception as exc:  # noqa: BLE001
            print(f"FAIL /{command} raised {exc!r}")
            ok = False
    if chat.s.mode != "dialogue" or chat.s.turns != 3 or chat.s.claude_effort != "high":
        print("FAIL slash commands did not apply")
        ok = False
    if chat.command("/quit") is not False:
        print("FAIL /quit should end the session")
        ok = False

    print("selftest: " + ("ok" if ok else "FAILURES"))
    return 0 if ok else 1


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    if args.selftest:
        return selftest()

    if not sys.stdin.isatty() or not sys.stdout.isatty():
        print("chat.py needs a terminal. For scripted use run duet.py, "
              "or try --selftest.", file=sys.stderr)
        return 2

    repo = Path(args.repo).expanduser().resolve()
    if not repo.is_dir():
        print(f"--repo is not a directory: {repo}", file=sys.stderr)
        return 2

    settings = Settings(
        mode=args.mode, profile=args.profile, personas=not args.no_personas,
        rounds=args.rounds, turns=args.turns, first=args.first,
        synthesizer=args.synthesizer, schema=args.schema, repo=repo,
        context_patterns=list(args.context or []),
        claude_model=args.claude_model, claude_effort=args.claude_effort,
        codex_model=args.codex_model, codex_effort=args.codex_effort,
        timeout=args.timeout,
    )
    try:
        return Chat(settings, fake=args.fake).run()
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
