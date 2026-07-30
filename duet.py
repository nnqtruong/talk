#!/usr/bin/env python3
"""duet - let Claude Code and Codex talk to each other about a question.

Two local CLIs, two different models, one neutral controller. Both run on your
existing subscriptions (Claude Pro/Max via Claude Code, ChatGPT via Codex), so
this spends plan allowance rather than API tokens.

    Question
      |- Fable (Claude Code) answers independently
      |- Sol   (Codex)       answers independently
      |- each critiques the other
      '- one of them writes the synthesis

The controller does not think. It hands out identical prompts, passes answers
between the two, caps the exchange, and writes a transcript. It never edits,
summarises, or takes a side.

Standard library only. Run `duet.py --fake "question"` to see the whole flow with
canned answers and zero calls.
"""

from __future__ import annotations

import argparse
import asyncio
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
PERSONA_DIR = HERE / "personas"


def default_runs_dir() -> Path:
    """Where transcripts go by default: local, and deliberately not next to the code.

    Transcripts are the one artifact here that accumulates whatever you happened to
    discuss, with no redaction step and no retention policy. Writing them beside
    duet.py means that if the checkout lives in a synced folder - OneDrive, Dropbox,
    iCloud - every transcript replicates to the cloud and to every other synced
    device, without anyone choosing that. Defaulting somewhere local makes the
    sensitive case fail closed; `--out` is then the deliberate act of sharing one.

    Override with $DUET_RUNS. Pass --out to put a specific run anywhere you like.
    """
    override = os.environ.get("DUET_RUNS")
    if override:
        return Path(override).expanduser()
    base = os.environ.get("XDG_DATA_HOME")
    root = Path(base).expanduser() if base else Path.home() / ".local" / "share"
    return root / "duet" / "runs"


DEFAULT_OUT = default_runs_dir()

# Folders that replicate what you write to somebody else's servers.
SYNC_MARKERS = ("CloudStorage", "OneDrive", "Dropbox", "Google Drive", "iCloud Drive", "Box Sync")


def sync_warning(path: Path) -> str | None:
    """Warn when transcripts are about to land in a cloud-synced folder."""
    text = str(path)
    hit = next((m for m in SYNC_MARKERS if m in text), None)
    if hit is None:
        return None
    return (
        f"transcripts are being written inside a {hit} folder, so every run will "
        f"replicate to the cloud and to your other devices.\n"
        f"           There is no redaction or retention step. Use --out, or set "
        f"$DUET_RUNS, to keep them local."
    )

# Codex usually is not on PATH: it ships inside the ChatGPT app and the VS Code
# extension. Look there before giving up.
CODEX_CANDIDATES = (
    "/Applications/ChatGPT.app/Contents/Resources/codex",
    "~/.vscode/extensions/openai.chatgpt-*/bin/*/codex",
    "~/.vscode-insiders/extensions/openai.chatgpt-*/bin/*/codex",
)


class DuetError(Exception):
    """Something the user needs to fix, printed without a traceback."""


# ----------------------------------------------------------------------
# subscriptions only - never API keys
# ----------------------------------------------------------------------
#
# Both CLIs authenticate through their own login flows (Claude Pro/Max via
# `claude`, ChatGPT via `codex login`). If an API key variable leaks into the
# child environment, the Claude CLI silently switches from the subscription to
# per-token API billing - same output, different bill, no warning. Stripping
# these is therefore a product guarantee, not tidiness.

API_KEY_ENV_VARS = (
    "ANTHROPIC_API_KEY",
    "ANTHROPIC_AUTH_TOKEN",
    "OPENAI_API_KEY",
    "OPENAI_ORG_ID",
    "AZURE_OPENAI_API_KEY",
)


def subscription_env() -> dict[str, str]:
    """Child environment for both CLIs: logged-in subscriptions, no API keys."""
    env = {k: v for k, v in os.environ.items() if k not in API_KEY_ENV_VARS}
    env.update({"NO_COLOR": "1", "TERM": "dumb", "PAGER": "cat"})
    return env


# Claude Code flags that pin the run to read-only, isolated, non-persistent
# behavior. `--allowedTools`/`--disallowedTools` alone are permission policy;
# these actually shrink what the run can reach:
#   --tools               restricts the built-in toolset itself
#   --strict-mcp-config   ignores the user's MCP servers (write-capable ones too)
#   --setting-sources ""  drops user/project/local settings and their allowlists
#   --no-session-persistence  print-mode runs leave nothing resumable behind
# Verified accepted on claude 2.1.72 (the PATH binary) on 2026-07-30.
CLAUDE_ISOLATION_FLAGS = (
    "--tools",
    "--strict-mcp-config",
    "--setting-sources",
    "--no-session-persistence",
)

_HELP_CACHE: dict[str, str] = {}


def _cli_help(exe: str) -> str:
    if exe not in _HELP_CACHE:
        try:
            proc = subprocess.run([exe, "--help"], capture_output=True,
                                  text=True, timeout=15, env=subscription_env())
            _HELP_CACHE[exe] = proc.stdout + proc.stderr
        except (OSError, subprocess.TimeoutExpired):
            _HELP_CACHE[exe] = ""
    return _HELP_CACHE[exe]


def missing_isolation_flags(exe: str) -> list[str]:
    """Isolation flags this claude binary does not advertise. Non-empty means
    the read-only guarantee cannot be pinned, and the caller must fail closed
    rather than run with silently weaker flags."""
    text = _cli_help(exe)
    if not text:
        return list(CLAUDE_ISOLATION_FLAGS)
    return [flag for flag in CLAUDE_ISOLATION_FLAGS if flag not in text]


READ_ONLY_TOOLS = "Read,Glob,Grep"


def claude_isolation_argv() -> list[str]:
    """The full read-only pin for a claude run, shared by both output modes.

    Tool restriction and permission policy are deliberately both present: the
    permission allow/deny pair stays as defense in depth even though --tools
    already shrinks the set, because the two mechanisms fail independently.
    """
    return [
        "--tools", READ_ONLY_TOOLS,
        "--allowedTools", READ_ONLY_TOOLS,
        "--disallowedTools", "Write,Edit,NotebookEdit,Bash,WebFetch,WebSearch,Task",
        "--strict-mcp-config",
        "--setting-sources", "",
        "--no-session-persistence",
    ]


def cli_version(exe: str) -> str:
    """First line of `exe --version`, or "". Never raises: version display is
    diagnostic, and a CLI that cannot answer is reported as unknown, not fatal."""
    try:
        proc = subprocess.run([exe, "--version"], capture_output=True,
                              text=True, timeout=10, env=subscription_env())
        return (proc.stdout or proc.stderr).strip().splitlines()[0][:120] if (proc.stdout or proc.stderr).strip() else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


# ----------------------------------------------------------------------
# the two speakers
# ----------------------------------------------------------------------


@dataclass
class Speaker:
    """One side of the conversation, backed by a local CLI."""

    name: str  # persona name, e.g. Fable. NOT a model - see --claude-model.
    kind: str  # "claude" | "codex"
    bin: str
    model: str = ""  # "" means inherit from the CLI's own config
    persona: str = ""
    effort: str = ""  # "" means inherit
    add_dirs: tuple[Path, ...] = ()

    @property
    def label(self) -> str:
        return f"{self.name} ({self.kind})"

    def resolve(self) -> str:
        found = shutil.which(self.bin)
        if found:
            return found
        if Path(self.bin).is_file():
            return str(Path(self.bin).resolve())
        raise DuetError(
            f"{self.name}: cannot find `{self.bin}`.\n"
            + (
                "  Codex ships inside the ChatGPT app or the VS Code extension.\n"
                "  Point at it with --codex-bin, or symlink it:\n"
                "    ln -s /Applications/ChatGPT.app/Contents/Resources/codex ~/.local/bin/codex"
                if self.kind == "codex"
                else "  Install Claude Code, or point at it with --claude-bin."
            )
        )

    def command(self, prompt: str, *, cwd: Path, scratch: Path) -> tuple[list[str], str | None, Path | None]:
        """Return (argv, stdin, output_file). Prompt goes on stdin either way."""
        exe = self.resolve()
        if self.kind == "claude":
            argv = [
                exe, "-p",
                "--output-format", "json",
                *claude_isolation_argv(),
            ]
            if self.model:
                argv += ["--model", self.model]
            if self.effort:
                argv += ["--effort", self.effort]
            for extra in self.add_dirs:
                argv += ["--add-dir", str(extra)]
            return argv, prompt, None

        out = scratch / f"sol-{int(time.time() * 1000)}.md"
        argv = [
            exe, "exec",
            "--sandbox", "read-only",
            "--skip-git-repo-check",
            "--color", "never",
            "--cd", str(cwd),
            "--output-last-message", str(out),
        ]
        if self.model:
            argv += ["--model", self.model]
        if self.effort:
            # Codex exposes reasoning effort through its config, not a flag.
            argv += ["-c", f'model_reasoning_effort="{self.effort}"']
        for extra in self.add_dirs:
            argv += ["--add-dir", str(extra)]
        argv.append("-")  # read the prompt from stdin
        return argv, prompt, out

    def stream_command(self, *, cwd: Path) -> list[str]:
        """argv for JSONL streaming, used by the chat UI.

        Verified against claude 2.1.220 and codex-cli 0.146.0:
        Claude emits token deltas (stream_event/content_block_delta); Codex does
        not - it sends the whole message at once in item.completed. The UI has to
        accommodate that asymmetry rather than pretend both stream.
        """
        exe = self.resolve()
        if self.kind == "claude":
            argv = [
                exe, "-p",
                "--output-format", "stream-json",
                "--include-partial-messages",
                "--verbose",  # required by the CLI for stream-json
                *claude_isolation_argv(),
            ]
            if self.model:
                argv += ["--model", self.model]
            if self.effort:
                argv += ["--effort", self.effort]
        else:
            argv = [
                exe, "exec", "--json",
                "--sandbox", "read-only",
                "--skip-git-repo-check",
                "--color", "never",
                "--cd", str(cwd),
            ]
            if self.model:
                argv += ["--model", self.model]
            if self.effort:
                argv += ["-c", f'model_reasoning_effort="{self.effort}"']
        for extra in self.add_dirs:
            argv += ["--add-dir", str(extra)]
        if self.kind == "codex":
            argv.append("-")
        return argv


@dataclass
class Reply:
    speaker: str
    text: str
    seconds: float
    cost_usd: float | None = None
    model: str = ""
    payload: dict[str, Any] | None = None  # the structured block, when --schema is on
    repairs: int = 0


async def ask(speaker: Speaker, prompt: str, *, cwd: Path, scratch: Path, timeout: int, fake: bool) -> Reply:
    if fake:
        await asyncio.sleep(0.05)
        body = _canned(speaker, prompt)
        if "## Required structured block" in prompt:
            body += _canned_payload(speaker, prompt)
        return Reply(speaker.name, body, 0.05, None, "fake")

    argv, stdin, out_file = speaker.command(prompt, cwd=cwd, scratch=scratch)
    scratch.mkdir(parents=True, exist_ok=True)
    if out_file is not None:
        out_file.unlink(missing_ok=True)

    env = subscription_env()
    started = time.monotonic()
    proc = await asyncio.create_subprocess_exec(
        *argv,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        cwd=str(cwd),
        env=env,
    )
    try:
        stdout_b, stderr_b = await asyncio.wait_for(
            proc.communicate(input=stdin.encode()), timeout=timeout
        )
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise DuetError(f"{speaker.label} timed out after {timeout}s")
    seconds = time.monotonic() - started

    stdout = stdout_b.decode("utf-8", "replace")
    stderr = stderr_b.decode("utf-8", "replace")

    if speaker.kind == "claude":
        text, cost, model = _parse_claude(stdout, stderr, proc.returncode or 0)
    else:
        text, cost, model = _parse_codex(out_file, stdout, stderr, proc.returncode or 0)

    if not text.strip():
        raise DuetError(
            f"{speaker.label} returned nothing (exit {proc.returncode}).\n"
            f"  {(stderr or stdout).strip()[-600:]}"
        )
    return Reply(speaker.name, text.strip(), seconds, cost, model)


def _parse_claude(stdout: str, stderr: str, code: int) -> tuple[str, float | None, str]:
    body = stdout.strip()
    payload: Any = None
    if body:
        try:
            payload = json.loads(body)
        except json.JSONDecodeError:
            start = body.find("{")
            if start > 0:
                try:
                    payload = json.loads(body[start:])
                except json.JSONDecodeError:
                    payload = None
    if not isinstance(payload, dict):
        if code != 0:
            raise DuetError(f"claude failed (exit {code}): {(stderr or stdout).strip()[-600:]}")
        return body, None, ""  # structured output missing; keep the text anyway
    if payload.get("is_error"):
        # On failure the CLI puts the real reason in `result` ("Invalid API key ·
        # Please run /login", "Claude AI usage limit reached|...") while `subtype`
        # often still says "success". Report the string, not the label.
        reason = str(payload.get("result") or "").strip()
        subtype = str(payload.get("subtype") or "")
        detail = reason or (subtype if subtype and subtype != "success" else "") or "unknown"
        raise DuetError(f"claude reported an error: {detail[:600]}")
    usage = payload.get("modelUsage") or {}
    model = ", ".join(sorted(usage)) if isinstance(usage, dict) and usage else str(payload.get("model") or "")
    cost = payload.get("total_cost_usd")
    return str(payload.get("result") or ""), (float(cost) if isinstance(cost, (int, float)) else None), model


_CODEX_NOISE = ("workdir:", "model:", "provider:", "sandbox:", "approval:", "reasoning", "tokens used", "codex", "user", "--------")


def _parse_codex(out_file: Path | None, stdout: str, stderr: str, code: int) -> tuple[str, float | None, str]:
    if out_file is not None and out_file.is_file():
        text = out_file.read_text(encoding="utf-8").strip()
        if text:
            return text, None, _sniff(stdout, r"model:\s*(\S+)")
    if code != 0:
        raise DuetError(f"codex failed (exit {code}): {(stderr or stdout).strip()[-600:]}")
    # Fall back to stdout with the run banner stripped.
    keep = [
        line for line in stdout.splitlines()
        if not any(line.strip().lower().startswith(p) for p in _CODEX_NOISE)
    ]
    return "\n".join(keep).strip(), None, _sniff(stdout, r"model:\s*(\S+)")


def _sniff(text: str, pattern: str) -> str:
    match = re.search(pattern, text)
    return match.group(1) if match else ""


# ----------------------------------------------------------------------
# prompts
# ----------------------------------------------------------------------

# ----------------------------------------------------------------------
# profiles
# ----------------------------------------------------------------------
#
# The software profile is what this started as: an architecture committee. Its
# prompts say "cite file.py:120", "argue from the code", and hand over a
# repository - all of which quietly narrow the scope. Ask it how to build a drone
# and both speakers dutifully grep your repo first.
#
# The general profile keeps the two lenses, which are domain-neutral (what breaks
# and who deals with it, versus what it takes to actually build the thing), and
# drops every software-specific instruction.


@dataclass(frozen=True)
class Profile:
    name: str
    evidence: str          # how to ground a claim
    argue_from: str        # what to reason from
    never_invent: str      # what fabrication looks like here
    context_authority: str # how context relates to what they can inspect
    show_repo: bool        # include the "repository you may read" section
    fable_persona: str
    sol_persona: str


SOFTWARE = Profile(
    name="software",
    evidence="Cite `path/to/file.py:120` or a named source.",
    argue_from="Argue from the question and, where relevant, from the code.",
    never_invent="Never invent file paths, numbers, benchmarks, or prior decisions.",
    context_authority="code, and say so explicitly if the code contradicts it.",
    show_repo=True,
    fable_persona="""\
Your instinct is to look at the system as a whole: boundaries, failure modes,
what happens under load or when a dependency dies, security and data handling,
and what this will cost to operate and maintain a year from now. You care about
what breaks and who gets paged.

Play to that instinct, but answer the actual question. Do not refuse to comment
on implementation detail if it matters.""",
    sol_persona="""\
Your instinct is to look at what it takes to actually build this: how it fits the
code that already exists, where the seams are, the concrete steps in order, what
the migration looks like, and what test or prototype would prove it works. You
care about whether it can be shipped.

Play to that instinct, but answer the actual question. Do not refuse to comment
on operational or design concerns if they matter.""",
)

GENERAL = Profile(
    name="general",
    evidence=(
        "Name the source: a measurement, a standard, a datasheet, a document, a "
        "regulation, a file and line - whatever the claim actually rests on."
    ),
    argue_from="Argue from the question and from what you actually know.",
    never_invent=(
        "Never invent numbers, sources, standards, part numbers, or prior "
        "decisions. If you are recalling something imperfectly, say so."
    ),
    context_authority=(
        "material below, and say so explicitly if what you can observe "
        "contradicts it."
    ),
    show_repo=False,
    fable_persona="""\
Your instinct is to look at the whole system and its life: where the boundaries
are, how it fails, what happens under stress or when one part gives out, safety
and regulatory exposure, and what it costs to run and maintain long after it is
finished. You care about what breaks and who has to deal with it.

Play to that instinct, but answer the actual question. Do not refuse to get
concrete about how the thing is made if that is what matters.""",
    sol_persona="""\
Your instinct is to look at what it takes to actually build the thing: the parts
and materials, what already exists that you can use, the concrete steps in order,
where the difficult joins are, and what test or prototype would prove it works.
You care about whether it can really be made, by these people, with what is at
hand.

Play to that instinct, but answer the actual question. Do not refuse to comment on
risk, operation or design if that is what matters.""",
)

PROFILES = {p.name: p for p in (SOFTWARE, GENERAL)}


def repo_block(profile: Profile, repo: Path) -> str:
    """The read-only repository section - only for profiles where code is the point."""
    if not profile.show_repo:
        return ""
    return f"\n## Repository you may read (read-only)\n\n`{repo}`\n"


def ground_rules(profile: Profile) -> str:
    return f"""\
## Ground rules

- You are one of two independent advisors, each a different model. Neither of you
  is in charge and neither reviews the other's work on their own authority. A
  human reads both of you and decides.
- Ground factual claims. {profile.evidence} If you have
  not verified something, say "I'm assuming" or "my estimate is" - never state it
  flatly as fact.
- {profile.never_invent}
- Do not agree to be agreeable, and do not manufacture disagreement to look
  rigorous. Say what you actually think.
- Be concrete and brief. Prefer specifics over hedged prose."""


# Kept for anything that imported it before profiles existed.
GROUND_RULES = ground_rules(SOFTWARE)


def opening_prompt(
    speaker: Speaker, question: str, *, repo: Path, other: str,
    spec: dict[str, str] | None = None, context: str = "",
    profile: Profile = SOFTWARE,
) -> str:
    tail = f"\n\n{schema_block(spec)}\n" if spec else ""
    ctx = f"\n{context}\n" if context else ""
    persona = f"\n{speaker.persona}\n" if speaker.persona else ""
    return f"""# Independent answer

You are **{speaker.name}**.
{persona}
{ground_rules(profile)}

## Your task

Answer the question below on your own terms.

The other advisor (**{other}**, a different model) is answering the same question
right now. You have not seen their answer and must not speculate about it. Do not
write "the other advisor will probably say...".
{profile.argue_from}

State plainly what you would need to know but do not, rather than filling the gap
with a guess presented as fact.
{repo_block(profile, repo)}{ctx}
## Question

{question}
{tail}"""


def exchange_prompt(
    speaker: Speaker,
    question: str,
    *,
    repo: Path,
    other: str,
    other_text: str,
    own_text: str,
    turn: int,
    final_turn: bool,
    spec: dict[str, str] | None = None,
    context: str = "",
    profile: Profile = SOFTWARE,
) -> str:
    tail = f"\n{schema_block(spec)}\n" if spec else ""
    ctx = f"\n{context}\n" if context else ""
    persona = f"\n{speaker.persona}\n" if speaker.persona else ""
    closing = (
        "This is the last exchange, so end with where you now stand and what is "
        "still unresolved between you."
        if final_turn
        else "There will be another exchange after this one."
    )
    return f"""# Exchange {turn}: respond to the other advisor

You are **{speaker.name}**.
{persona}
{ground_rules(profile)}

## Your task

**{other}** has answered the same question. Their response is below, after yours.

Work through it:

- Where are they right? Say so specifically. Conceding a good point is a strength.
- Where are they wrong, and why? Be precise about which claim you are rejecting.
- What are they assuming without evidence? Name it.
- Where do you now think you were wrong? Revise your own position and say what
  changed.
- For anything still contested: what observation, test, or measurement would
  settle it? If nothing could, say that - it means it is a judgement call, not a
  factual dispute.

Do not rewrite their answer for them, and do not restate your own answer whole.
Engage with what they actually said. {closing}
{repo_block(profile, repo)}{ctx}
## The question

{question}

---

## Your previous response

{own_text}

---

## {other}'s response

{other_text}
{tail}"""


# ----------------------------------------------------------------------
# project context
# ----------------------------------------------------------------------

CONVENTION_FILE = ".duet/context.md"
CONTEXT_WARN_CHARS = 80_000


@dataclass
class Context:
    """Text handed to both speakers verbatim, plus directories both may read.

    The point is symmetry. `--repo` only grants read access, and each CLI then
    picks up its *own* vendor file (Claude Code reads CLAUDE.md, Codex reads
    AGENTS.md), so a repo with only one of those briefs one speaker and not the
    other. Anything in here reaches both, byte for byte.
    """

    files: list[tuple[str, str]] = field(default_factory=list)  # (label, body)
    add_dirs: list[Path] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)

    @property
    def chars(self) -> int:
        return sum(len(body) for _, body in self.files)

    def block(self, profile: "Profile" = None) -> str:
        if not self.files:
            return ""
        authority = (profile or SOFTWARE).context_authority
        parts = [
            "## Project context",
            "",
            "The human provided the following. Both advisors received exactly this text,",
            "byte for byte. Treat it as authoritative over anything you infer from the",
            authority,
            "",
        ]
        for label, body in self.files:
            parts += [f"### {label}", "", body.strip(), ""]
        return "\n".join(parts)


def load_context(patterns: list[str] | None, add_dirs: list[str] | None, repo: Path) -> Context:
    """Resolve --context patterns (and the .duet/context.md convention) into text."""
    ctx = Context()
    seen: set[Path] = set()

    # (pattern, named_explicitly). A file you named by hand must not be skipped
    # quietly; a glob member or the convention file may be.
    candidates: list[tuple[str, bool]] = [
        (p, not any(ch in p for ch in "*?[")) for p in (patterns or [])
    ]
    convention = repo / CONVENTION_FILE
    if convention.is_file():
        candidates.insert(0, (str(convention), False))

    for pattern, named in candidates:
        expanded = os.path.expanduser(pattern)
        matches = sorted(glob.glob(expanded, recursive=True)) or ([expanded] if Path(expanded).exists() else [])
        if not matches:
            raise DuetError(
                f"--context matched nothing: {pattern}\n"
                "  Quote globs so duet expands them itself, e.g. --context 'docs/*.md'"
            )
        for match in matches:
            path = Path(match).resolve()
            if path in seen:
                continue
            if path.is_dir():
                raise DuetError(f"--context is a directory, not a file: {path}\n  Try --context '{path}/*.md'")
            try:
                body = path.read_text(encoding="utf-8")
            except UnicodeDecodeError:
                raise DuetError(f"--context file is not UTF-8 text: {path}")
            except OSError as exc:
                raise DuetError(f"--context cannot read {path}: {exc}")
            if not body.strip():
                # Never drop this quietly. A context file you named and that
                # contributes nothing is almost always an unsaved editor buffer.
                if named:
                    raise DuetError(
                        f"--context file is empty: {path}\n"
                        "  Nothing would reach either speaker. Unsaved editor buffer?\n"
                        "  Save the file, or drop the --context flag."
                    )
                ctx.warnings.append(f"skipped {path} - it is empty")
                continue
            seen.add(path)
            try:
                label = str(path.relative_to(repo))
            except ValueError:
                label = str(path)
            ctx.files.append((label, body))

    for raw in add_dirs or []:
        path = Path(os.path.expanduser(raw)).resolve()
        if not path.is_dir():
            raise DuetError(f"--add-dir is not a directory: {path}")
        if path not in ctx.add_dirs:
            ctx.add_dirs.append(path)
    return ctx


def context_asymmetry(repo: Path) -> str | None:
    """Warn when only one vendor's project file exists, briefing one speaker only."""
    claude_md = (repo / "CLAUDE.md").is_file()
    agents_md = (repo / "AGENTS.md").is_file()
    if claude_md == agents_md:
        return None
    have, missing, briefed = (
        ("CLAUDE.md", "AGENTS.md", "Fable") if claude_md else ("AGENTS.md", "CLAUDE.md", "Sol")
    )
    return (
        f"{have} exists but {missing} does not, so only {briefed} gets it automatically.\n"
        f"           Pass --context {have} to give both the same brief."
    )


# ----------------------------------------------------------------------
# structured output
# ----------------------------------------------------------------------

# Field -> type. Types: "str", "list[str]", "number", "confidence" (0.0-1.0).
DEFAULT_SCHEMA: dict[str, str] = {
    "recommendation": "str",
    "reasoning_summary": "list[str]",
    "assumptions": "list[str]",
    "risks": "list[str]",
    "confidence": "confidence",
    "evidence_needed": "list[str]",
}

_TYPE_HINTS = {
    "str": '"a single sentence"',
    "list[str]": '["one point", "another point"]',
    "number": "0",
    "confidence": "0.0",
}

_FENCE_RE = re.compile(
    r"^[ \t]*```[ \t]*(?P<lang>[A-Za-z0-9_+-]*)[ \t]*\n(?P<body>.*?)\n[ \t]*```[ \t]*$",
    re.DOTALL | re.MULTILINE,
)


def load_schema(path: str | None) -> dict[str, str]:
    """Schema spec from a JSON file, or the built-in default.

    Values may be type names ("str", "list[str]", "number", "confidence") or
    example values, in which case the type is inferred from them.
    """
    if not path:
        return dict(DEFAULT_SCHEMA)
    file = Path(path).expanduser()
    if not file.exists():
        raise DuetError(f"--schema-file not found: {file}")
    if not file.is_file():
        raise DuetError(f"--schema-file is not a regular file: {file}")
    try:
        raw = json.loads(file.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise DuetError(f"--schema is not valid JSON: {exc}")
    if not isinstance(raw, dict) or not raw:
        raise DuetError("--schema must be a non-empty JSON object of field -> type or example")

    spec: dict[str, str] = {}
    for field_name, value in raw.items():
        if isinstance(value, str) and value in _TYPE_HINTS:
            spec[field_name] = value
        elif isinstance(value, list):
            spec[field_name] = "list[str]"
        elif isinstance(value, bool):
            raise DuetError(f"--schema: field {field_name!r} is a boolean; not supported")
        elif isinstance(value, (int, float)):
            spec[field_name] = "confidence" if 0 <= float(value) <= 1 else "number"
        else:
            spec[field_name] = "str"
    return spec


def schema_template(spec: dict[str, str]) -> str:
    body = ",\n".join(f'  "{name}": {_TYPE_HINTS[kind]}' for name, kind in spec.items())
    return "{\n" + body + "\n}"


def schema_block(spec: dict[str, str]) -> str:
    confidence_note = ""
    if any(kind == "confidence" for kind in spec.values()):
        names = [n for n, k in spec.items() if k == "confidence"]
        confidence_note = (
            f"\n- `{names[0]}` is a number from 0.0 to 1.0. Use it honestly: 0.9 means you "
            "would be surprised to be wrong, 0.5 means you are guessing. Do not default "
            "to 0.8 for everything."
        )
    return f"""## Required structured block

After your prose, as the **last thing in your response**, emit exactly one fenced
```json block with this shape and nothing else in it:

```json
{schema_template(spec)}
```

Rules:

- Every field is required. Use `[]` for a list with no entries rather than
  omitting it - silence should be explicit.
- Lists hold short strings, one idea each. Do not nest objects.
- The block must agree with your prose. If your prose hedges, the confidence must
  be low; if you name a risk above, it belongs in `risks`.
- `assumptions` is for things you did not verify. If you state something as fact
  in the prose without evidence, it belongs here instead.
- `evidence_needed` is what would actually settle the open questions - a
  measurement, a test, a document. Not "more research".{confidence_note}"""


def extract_payload(text: str) -> tuple[dict[str, Any] | None, str]:
    """Pull the last JSON object out of a response. Returns (payload, prose)."""
    found: list[tuple[re.Match[str], dict[str, Any]]] = []
    for match in _FENCE_RE.finditer(text):
        if (match.group("lang") or "").lower() not in ("", "json", "jsonc", "json5"):
            continue
        try:
            parsed = json.loads(match.group("body"))
        except json.JSONDecodeError:
            continue
        if isinstance(parsed, dict):
            found.append((match, parsed))
    if not found:
        return None, text.strip()
    match, payload = found[-1]
    prose = (text[: match.start()] + text[match.end() :]).strip()
    return payload, prose


def validate_payload(payload: Any, spec: dict[str, str]) -> list[str]:
    if not isinstance(payload, dict):
        return ["the block must be a JSON object"]
    errors: list[str] = []
    for name, kind in spec.items():
        if name not in payload or payload[name] is None:
            errors.append(f"`{name}` is missing (required)")
            continue
        value = payload[name]
        if kind == "str":
            if not isinstance(value, str) or not value.strip():
                errors.append(f"`{name}` must be a non-empty string")
        elif kind == "list[str]":
            if isinstance(value, str):
                errors.append(f"`{name}` must be a list of strings, not a single string")
            elif not isinstance(value, list):
                errors.append(f"`{name}` must be a list")
            else:
                for index, item in enumerate(value):
                    if not isinstance(item, str) or not item.strip():
                        errors.append(f"`{name}[{index}]` must be a non-empty string")
        elif kind in ("number", "confidence"):
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                errors.append(f"`{name}` must be a number")
            elif kind == "confidence" and not 0.0 <= float(value) <= 1.0:
                errors.append(f"`{name}` must be between 0.0 and 1.0, got {value}")
    for extra in sorted(set(payload) - set(spec)):
        errors.append(f"`{extra}` is not in the schema; remove it")
    return errors


def repair_prompt(spec: dict[str, str], errors: list[str], previous: str) -> str:
    listed = "\n".join(f"- {e}" for e in errors)
    excerpt = previous[-3000:] if len(previous) > 3000 else previous
    return f"""# Fix your structured block

Your previous response was rejected: the JSON block at the end did not match the
required shape.

## What was wrong

{listed}

## What to do

Return the **same analysis and the same conclusions** with a corrected block. Do
not change your recommendation, lower your confidence, or drop a risk to make
validation pass - fix the structure only.

{schema_block(spec)}

## Your previous response

{excerpt}
"""


async def ask_structured(
    speaker: Speaker,
    prompt: str,
    *,
    spec: dict[str, str] | None,
    repairs: int,
    **kw: Any,
) -> Reply:
    """Ask, then enforce the schema, with a bounded number of repair attempts."""
    reply = await ask(speaker, prompt, **kw)
    if spec is None:
        return reply

    attempt = 0
    while True:
        payload, prose = extract_payload(reply.text)
        errors = (
            ["no ```json block found at the end of the response"]
            if payload is None
            else validate_payload(payload, spec)
        )
        if not errors:
            reply.payload = payload
            reply.text = prose or reply.text
            reply.repairs = attempt
            return reply
        if attempt >= repairs:
            # Keep the prose. A malformed block is worth flagging, not worth
            # discarding a real answer over.
            reply.payload = None
            reply.repairs = attempt
            reply.text = (
                reply.text
                + "\n\n> **Note from duet:** this response's structured block never "
                + f"validated ({len(errors)} error(s): {errors[0]}).\n"
            )
            return reply
        attempt += 1
        follow_up = await ask(speaker, repair_prompt(spec, errors, reply.text), **kw)
        follow_up.cost_usd = (reply.cost_usd or 0) + (follow_up.cost_usd or 0) or None
        follow_up.seconds += reply.seconds
        reply = follow_up


DIALOGUE_RULES = """\
## How this discussion works

- You are in a live, turn-taking discussion. The other speaker is a different
  model, running as a separate process. A controller relays each turn between you.
  Everything attributed to them below is genuinely theirs.
- **Write only your own turn.** Never write the other speaker's lines, never
  invent what they said or predict what they will say next. If you need something
  from them, ask for it and stop talking. Fabricating their side is the one thing
  that makes this whole exercise worthless.
- **One turn is a few sentences, not an essay.** Make one point, or answer the
  point just made. Leave room for a reply.
- Respond to what they actually just said. Name or quote the specific thing you
  are picking up.
- Do not restate your whole position each turn. The reader can see the history.
- Do not narrate the format ("as an AI", "in this turn I will"). Just talk."""

CONVERGED = "[CONVERGED]"
IMPASSE = "[IMPASSE]"

_STOP_RULE = f"""
- If there is genuinely nothing left to settle, end your turn with `{CONVERGED}`.
  If you have hit a real impasse where more talking will not help, end with
  `{IMPASSE}`. Use neither to close the conversation early out of politeness, and
  neither while a question you asked is still unanswered."""


def dialogue_prompt(
    speaker: Speaker,
    question: str,
    *,
    repo: Path,
    other: str,
    history: list[tuple[str, str]],
    turn: int,
    total: int,
    context: str = "",
    profile: Profile = SOFTWARE,
) -> str:
    """One turn of a sequential discussion, with the real history so far."""
    final = turn == total

    if not history:
        task = f"""## Your turn (turn 1 of {total})

You are opening. State your initial position in a few sentences - the shortest
version that {other} can actually push back on. Do not write an essay, and do not
try to cover everything; there are {total - 1} turns after this one."""
    else:
        last_speaker = history[-1][0]
        task = f"""## Your turn (turn {turn} of {total})

Respond to what **{last_speaker}** just said."""
        if final:
            task += f"""

This is the **final turn**. Close it out: say where you now stand, what {other}
changed your mind about if anything, and what is still unresolved between you."""

    lines = [
        f"# Discussion with {other} - turn {turn} of {total}",
        "",
        f"You are **{speaker.name}**.",
        "",
        *([speaker.persona, ""] if speaker.persona else []),
        DIALOGUE_RULES + ("" if final else _STOP_RULE),
        "",
        ground_rules(profile),
        "",
        *([f"## Repository you may read (read-only)\n\n`{repo}`", ""]
          if profile.show_repo else []),
        (context + "\n" if context else "") + f"## The question under discussion\n\n{question}",
        "",
    ]
    if history:
        lines.append("## The discussion so far\n")
        for index, (who, text) in enumerate(history, start=1):
            lines.append(f"**{who}** (turn {index}):\n\n{text}\n")
        lines.append("---\n")
    lines.append(task)
    return "\n".join(lines)


def synthesis_prompt(question: str, transcript: str, *, synthesizer: str) -> str:
    return f"""# Synthesis

You are **{synthesizer}**. You have just finished a conversation with another
advisor, a different model, about the question below. The full exchange follows.

Write the final answer for the human who asked.

You are one of the two participants, not an impartial judge, so hold to this:

- Do not quietly resolve a disagreement in your own favour. If the two of you did
  not settle something, say so and give both positions in their own terms.
- Separate **what you both agreed on** from **what remains contested**. A reader
  must be able to tell which is which at a glance.
- Keep every unverified assumption visible. Do not launder an estimate into a
  fact by restating it confidently.
- Where you disagreed, say what would settle it.
- Then give your recommendation, clearly labelled as yours, with your reasoning.

Structure it as:

1. **Short answer** - two or three sentences.
2. **What we agreed on**
3. **What we did not agree on** - both positions, and what would settle each.
4. **Assumptions this rests on**
5. **My recommendation** - and what would change my mind.

## Question

{question}

---

{transcript}
"""


# ----------------------------------------------------------------------
# the conversation
# ----------------------------------------------------------------------


@dataclass
class Transcript:
    question: str
    turns: list[tuple[str, Reply]] = field(default_factory=list)  # (stage, reply)
    synthesis: Reply | None = None
    note: str = ""  # e.g. [CONVERGED] or [IMPASSE], if a speaker called one
    spec: dict[str, str] | None = None

    def add(self, stage: str, reply: Reply) -> None:
        self.turns.append((stage, reply))

    def render(self, *, include_synthesis: bool = True) -> str:
        out = [f"# duet: {self.question}", ""]
        if self.note.startswith("INCOMPLETE"):
            # A run that died is not the same as a speaker choosing to stop, and
            # "a speaker called INCOMPLETE" would read as if one had.
            out += [f"> **{self.note}**", "",
                    "> The turns below are the ones that finished. Nothing after them ran.", ""]
        elif self.note:
            out += [f"_Ended early: a speaker called `{self.note}`._", ""]
        for stage, reply in self.turns:
            cost = f", ${reply.cost_usd:.4f}" if reply.cost_usd else ""
            out += [
                f"## {stage} - {reply.speaker}",
                "",
                f"_{reply.seconds:.0f}s{cost}"
                + (f", {reply.model}" if reply.model and reply.model != "fake" else "")
                + "_",
                "",
                reply.text,
                "",
            ]
            if reply.payload is not None:
                out += ["```json", json.dumps(reply.payload, indent=2), "```", ""]
        if include_synthesis and self.synthesis is not None:
            out += [f"## Synthesis - {self.synthesis.speaker}", "", self.synthesis.text, ""]
        return "\n".join(out)

    @property
    def total_cost(self) -> float:
        total = sum(r.cost_usd or 0 for _, r in self.turns)
        if self.synthesis is not None:
            total += self.synthesis.cost_usd or 0
        return total


async def discuss(
    a: Speaker,
    b: Speaker,
    question: str,
    *,
    turns: int,
    synthesizer: str,
    repo: Path,
    scratch: Path,
    timeout: int,
    fake: bool,
    log,
    context: str = "",
    profile: Profile = SOFTWARE,
    transcript: Transcript | None = None,
) -> Transcript:
    """Sequential turn-taking. One speaks, the other actually hears it, then replies.

    This is the only honest way to get a discussion out of two separate processes.
    Asked to converse in parallel, a model will invent the other's lines - so each
    turn here waits for the previous one and carries the real history.
    """
    # main owns this when it passes one in, so an interrupted run keeps its turns.
    transcript = transcript if transcript is not None else Transcript(question=question)
    history: list[tuple[str, str]] = []
    order = [a, b]
    stopped = ""

    for turn in range(1, turns + 1):
        speaker = order[(turn - 1) % 2]
        other = order[turn % 2]
        log(f"\n>> Turn {turn} of {turns}: {speaker.name}")
        reply = await ask(
            speaker,
            dialogue_prompt(
                speaker, question, repo=repo, other=other.name,
                history=history, turn=turn, total=turns, context=context, profile=profile,
            ),
            cwd=repo, scratch=scratch, timeout=timeout, fake=fake,
        )
        transcript.add(f"Turn {turn}", reply)
        history.append((speaker.name, reply.text))
        log(f"   {_preview(reply.text)}  ({reply.seconds:.0f}s{_cost(reply)})")

        tail = reply.text.rstrip()[-40:]
        if CONVERGED in tail or IMPASSE in tail:
            stopped = CONVERGED if CONVERGED in tail else IMPASSE
            log(f"\n   {speaker.name} called {stopped} - ending the discussion early")
            break

    transcript.note = stopped
    if synthesizer != "none":
        speaker = a if (a.name.lower() == synthesizer.lower() or a.kind == synthesizer) else b
        log(f"\n>> Synthesis by {speaker.name}")
        transcript.synthesis = await ask(
            speaker,
            synthesis_prompt(question, transcript.render(include_synthesis=False), synthesizer=speaker.name),
            cwd=repo, scratch=scratch, timeout=timeout, fake=fake,
        )
        log(f"   done ({transcript.synthesis.seconds:.0f}s{_cost(transcript.synthesis)})")
    return transcript


def build_comparison(transcript: Transcript) -> str:
    """Both speakers' structured blocks side by side - the point of --schema.

    Two prose answers are hard to compare; two blocks with the same keys are not.
    Confidence movement across the exchange is the most informative part: a
    speaker who did not budge at all is as interesting as one who flipped.
    """
    spec = transcript.spec or {}
    have = [(stage, r) for stage, r in transcript.turns if r.payload]
    if not have:
        return "# Structured comparison\n\n_No valid structured blocks were produced._\n"

    speakers: list[str] = []
    for _, reply in have:
        if reply.speaker not in speakers:
            speakers.append(reply.speaker)
    stages: list[str] = []
    for stage, _ in have:
        if stage not in stages:
            stages.append(stage)

    def cell(stage: str, speaker: str, field_name: str) -> Any:
        for s, reply in have:
            if s == stage and reply.speaker == speaker:
                return (reply.payload or {}).get(field_name)
        return None

    out = [f"# Structured comparison", "", f"**Question:** {transcript.question}", ""]

    scalars = [n for n, k in spec.items() if k in ("str", "number", "confidence")]
    for field_name in scalars:
        out += [f"## {field_name}", "", "| Stage | " + " | ".join(speakers) + " |",
                "| --- | " + " | ".join("---" for _ in speakers) + " |"]
        for stage in stages:
            values = []
            for speaker in speakers:
                value = cell(stage, speaker, field_name)
                if isinstance(value, float):
                    values.append(f"{value:.2f}")
                else:
                    values.append(str(value or "-").replace("|", "\\|").replace("\n", " "))
            out.append(f"| {stage} | " + " | ".join(values) + " |")
        out.append("")

    confidence_fields = [n for n, k in spec.items() if k == "confidence"]
    if confidence_fields and len(stages) > 1:
        field_name = confidence_fields[0]
        out += [f"## Movement in {field_name}", ""]
        for speaker in speakers:
            first = cell(stages[0], speaker, field_name)
            last = cell(stages[-1], speaker, field_name)
            if isinstance(first, (int, float)) and isinstance(last, (int, float)):
                delta = float(last) - float(first)
                arrow = "unchanged" if abs(delta) < 1e-9 else f"{delta:+.2f}"
                out.append(f"- **{speaker}**: {float(first):.2f} -> {float(last):.2f} ({arrow})")
        out += ["", "_A speaker who did not move at all is worth a second look: either the "
                    "other side had nothing, or they were not listening._", ""]

    lists = [n for n, k in spec.items() if k == "list[str]"]
    for field_name in lists:
        out += [f"## {field_name}", ""]
        for speaker in speakers:
            out.append(f"**{speaker}**")
            out.append("")
            for stage in stages:
                items = cell(stage, speaker, field_name) or []
                if not isinstance(items, list) or not items:
                    continue
                out.append(f"_{stage}_")
                out += [f"- {item}" for item in items]
                out.append("")
    return "\n".join(out) + "\n"


def _preview(text: str, width: int = 66) -> str:
    """First meaningful line of a turn, for live progress."""
    for line in text.strip().splitlines():
        clean = line.strip().lstrip("#*_- ").strip()
        if clean:
            return clean[:width] + ("..." if len(clean) > width else "")
    return "(empty)"


async def converse(
    a: Speaker,
    b: Speaker,
    question: str,
    *,
    rounds: int,
    synthesizer: str,
    repo: Path,
    scratch: Path,
    timeout: int,
    fake: bool,
    log,
    context: str = "",
    profile: Profile = SOFTWARE,
    spec: dict[str, str] | None = None,
    repairs: int = 1,
    transcript: Transcript | None = None,
) -> Transcript:
    transcript = transcript if transcript is not None else Transcript(question=question, spec=spec)
    transcript.spec = spec
    call = dict(cwd=repo, scratch=scratch, timeout=timeout, fake=fake)
    structured = dict(spec=spec, repairs=repairs, **call)

    log(f"\n>> Independent answers ({a.name} and {b.name}, in parallel)")
    first = await asyncio.gather(
        ask_structured(a, opening_prompt(a, question, repo=repo, other=b.name, spec=spec, context=context, profile=profile), **structured),
        ask_structured(b, opening_prompt(b, question, repo=repo, other=a.name, spec=spec, context=context, profile=profile), **structured),
    )
    latest = {a.name: first[0], b.name: first[1]}
    for reply in first:
        transcript.add("Independent answer", reply)
        log(f"   {reply.speaker} answered ({reply.seconds:.0f}s{_cost(reply)}{_repaired(reply)})")

    for turn in range(1, rounds + 1):
        final = turn == rounds
        log(f"\n>> Exchange {turn} of {rounds}")
        replies = await asyncio.gather(
            ask_structured(
                a,
                exchange_prompt(a, question, repo=repo, other=b.name, other_text=latest[b.name].text,
                                own_text=latest[a.name].text, turn=turn, final_turn=final, spec=spec, context=context, profile=profile),
                **structured,
            ),
            ask_structured(
                b,
                exchange_prompt(b, question, repo=repo, other=a.name, other_text=latest[a.name].text,
                                own_text=latest[b.name].text, turn=turn, final_turn=final, spec=spec, context=context, profile=profile),
                **structured,
            ),
        )
        for reply in replies:
            transcript.add(f"Exchange {turn}", reply)
            log(f"   {reply.speaker} replied ({reply.seconds:.0f}s{_cost(reply)}{_repaired(reply)})")
        latest = {a.name: replies[0], b.name: replies[1]}

    if synthesizer != "none":
        speaker = a if a.name.lower() == synthesizer.lower() or a.kind == synthesizer else b
        log(f"\n>> Synthesis by {speaker.name}")
        transcript.synthesis = await ask(
            speaker,
            synthesis_prompt(question, transcript.render(include_synthesis=False), synthesizer=speaker.name),
            cwd=repo, scratch=scratch, timeout=timeout, fake=fake,
        )
        log(f"   done ({transcript.synthesis.seconds:.0f}s{_cost(transcript.synthesis)})")

    return transcript


def _cost(reply: Reply) -> str:
    return f", ${reply.cost_usd:.4f}" if reply.cost_usd else ""


def _repaired(reply: Reply) -> str:
    if reply.repairs and reply.payload is not None:
        return f", block repaired x{reply.repairs}"
    if reply.repairs and reply.payload is None:
        return ", BLOCK INVALID"
    return ""


# ----------------------------------------------------------------------
# personas
# ----------------------------------------------------------------------

FABLE_PERSONA = """\
Your instinct is to look at the system as a whole: boundaries, failure modes,
what happens under load or when a dependency dies, security and data handling,
and what this will cost to operate and maintain a year from now. You care about
what breaks and who gets paged.

Play to that instinct, but answer the actual question. Do not refuse to comment
on implementation detail if it matters."""

SOL_PERSONA = """\
Your instinct is to look at what it takes to actually build this: how it fits the
code that already exists, where the seams are, the concrete steps in order, what
the migration looks like, and what test or prototype would prove it works. You
care about whether it can be shipped.

Play to that instinct, but answer the actual question. Do not refuse to comment
on operational or design concerns if they matter."""


def load_persona(name: str, default: str, *, enabled: bool = True,
                 profile: str = "software") -> str:
    """Persona text from a file, if present, else the profile's built-in default.

    Files are looked up per profile - `personas/general-fable.md` before
    `personas/fable.md` - because a lens written for code ("where the seams are",
    "the migration") is wrong for a question about a drone. The unprefixed files
    apply to the software profile only, which is what they were written for.

    Everything before the first `---` line is notes for the human editing the
    file and is stripped; only what follows reaches the model. Without that split,
    "edit this file to..." ends up in the prompt as an instruction.
    """
    if not enabled:
        # No lens at all: both get byte-identical prompts, so any difference in
        # the answers is the models rather than something you told them to be.
        return ""
    candidates = [PERSONA_DIR / f"{profile}-{name.lower()}.md"]
    if profile == "software":
        candidates.append(PERSONA_DIR / f"{name.lower()}.md")
    path = next((c for c in candidates if c.is_file()), None)
    if path is None:
        return default
    text = path.read_text(encoding="utf-8")
    parts = re.split(r"^---\s*$", text, maxsplit=1, flags=re.MULTILINE)
    body = (parts[1] if len(parts) > 1 else parts[0]).strip()
    if len(parts) == 1:  # no separator: drop a leading H1 and use the rest
        body = re.sub(r"^#.*$", "", body, count=1, flags=re.MULTILINE).strip()
    return body or default


# ----------------------------------------------------------------------
# fake mode
# ----------------------------------------------------------------------


def _canned_payload(speaker: Speaker, prompt: str) -> str:
    """A schema-shaped block for --fake, built from the template in the prompt."""
    match = re.search(r"```json\n(\{.*?\})\n```", prompt, re.DOTALL)
    if not match:
        return ""
    try:
        template = json.loads(re.sub(r"0\.0|\b0\b", "0", match.group(1)))
    except json.JSONDecodeError:
        return ""
    later = "Exchange" in prompt or "Fix your structured" in prompt
    filled: dict[str, Any] = {}
    for key, value in template.items():
        if isinstance(value, list):
            filled[key] = [f"{speaker.name}: {key} item one", f"{speaker.name}: {key} item two"]
        elif isinstance(value, (int, float)):
            filled[key] = (0.72 if speaker.name == "Fable" else 0.55) + (0.08 if later else 0)
        else:
            filled[key] = f"{speaker.name}: extract behind an adapter first"
    return "\n\n```json\n" + json.dumps(filled, indent=2) + "\n```\n"


def _canned(speaker: Speaker, prompt: str) -> str:
    if prompt.lstrip().startswith("# Discussion"):
        match = re.search(r"turn (\d+) of (\d+)", prompt)
        turn, total = (int(match.group(1)), int(match.group(2))) if match else (1, 1)
        if turn == 1:
            return (
                "I'd keep billing in place behind a module boundary first. The seam is "
                "untested, and extracting it now means discovering the boundary is wrong "
                "while also running two deploys.\n\n_(canned --fake turn; no model called)_"
            )
        if turn == total:
            return (
                "Where I land: module boundary first, extraction once the write path is "
                "traced. You moved me on the deploy risk being smaller than I said. Still "
                "unresolved between us: whether the trace is worth a week.\n\n"
                "_(canned --fake turn; no model called)_"
            )
        return (
            f"Picking up your point about the deploy cost - that's fair, I overstated it. "
            f"But you're treating the write volume as known and neither of us has measured "
            f"it. What would change your mind?\n\n_(canned --fake turn {turn}; no model called)_"
        )
    if prompt.lstrip().startswith("# Synthesis"):
        return (
            "**Short answer.** Both of us favour an incremental path; we disagree on "
            "whether the shadow-read phase is worth its complexity.\n\n"
            "**What we agreed on.** The seam belongs at the billing module boundary.\n\n"
            "**What we did not agree on.** Sol thinks shadow reads are premature; I "
            "think cutover without them is unsafe. A one-hour production trace of "
            "concurrent writers would settle it.\n\n"
            "**Assumptions this rests on.** That peak write volume is near 400 rps - "
            "neither of us verified this.\n\n"
            "**My recommendation.** Incremental extraction, with shadow reads kept "
            "until the trace comes back. I'd change my mind if the trace shows a "
            "single writer.\n\n_(canned text from --fake; no model was called)_"
        )
    if prompt.lstrip().startswith("# Exchange"):
        return (
            f"_{speaker.name} responding to the other advisor._\n\n"
            "**Where they're right.** The single-writer assumption is load-bearing and "
            "I did not check it. Conceded.\n\n"
            "**Where I disagree.** They treat 400 rps as a design input; it is an "
            "estimate nobody measured.\n\n"
            "**What would settle it.** One hour of production write traces.\n\n"
            "_(canned text from --fake; no model was called)_"
        )
    return (
        f"_{speaker.name}'s independent answer._\n\n"
        "I'd extract the module behind an adapter rather than standing up a new "
        "service immediately, because the boundary is untested.\n\n"
        "**Assuming** peak write volume is around 400 rps - I have not verified "
        "this - a single-writer cutover is the main risk.\n\n"
        "_(canned text from --fake; no model was called)_"
    )


# ----------------------------------------------------------------------
# cli
# ----------------------------------------------------------------------


def find_codex(explicit: str | None) -> str:
    if explicit:
        return explicit
    if shutil.which("codex"):
        return "codex"
    for pattern in CODEX_CANDIDATES:
        for match in sorted(glob.glob(os.path.expanduser(pattern)), reverse=True):
            if os.path.isfile(match):
                return match
    return "codex"  # let resolve() produce the helpful error


def slugify(text: str, limit: int = 40) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug[:limit].rstrip("-") or "question"


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="duet",
        description=(
            "Have Claude Code and Codex answer a question independently, critique each "
            "other, and produce a synthesis. Uses your Claude and ChatGPT "
            "subscriptions via the local CLIs - no API keys."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""examples:
  duet.py --fake "should we split billing out?"        see the flow, zero calls
  duet.py --dry-run "..."                              show the commands, run nothing
  duet.py "is this cache invalidation correct?"         5 calls: 2 + 2 + 1
  duet.py --mode dialogue "monolith or services?"       real turn-taking, 6 turns
  duet.py --mode dialogue --turns 4 --first sol "..."   Sol opens, 4 turns
  duet.py --rounds 2 --synthesizer none "..."           longer debate, no synthesis
  duet.py --repo ~/code/api "where should auth live?"   let them read a codebase

two modes:
  parallel   both answer blind, then critique each other. Independent, but they
             never actually hear each other mid-thought.
  dialogue   strict alternating turns, each speaker sees the real history. Slower
             (sequential, not parallel) but it is an actual conversation.
""",
    )
    parser.add_argument("question", nargs="?", help="the question, or - to read stdin")
    parser.add_argument("--mode", default="parallel", choices=["parallel", "dialogue"],
                        help="parallel: independent answers then critiques. "
                             "dialogue: sequential turn-taking (default: parallel)")
    parser.add_argument("--turns", type=int, default=6, metavar="N",
                        help="dialogue mode: total alternating turns (default: 6, i.e. 3 each)")
    parser.add_argument("--first", default="fable", choices=["fable", "sol"],
                        help="dialogue mode: who opens (default: fable)")
    parser.add_argument("--rounds", type=int, default=1, metavar="N",
                        help="parallel mode: critique exchanges after the independent answers (default: 1)")
    # A flag plus a separate file option, deliberately: `--schema` with an optional
    # value would swallow the question in `duet --schema "my question"`.
    # default=None means "not specified", which lets dialogue mode opt out silently
    # while still erroring if you ask for a schema there explicitly.
    parser.add_argument("--schema", action=argparse.BooleanOptionalAction, default=None,
                        help="require a structured JSON block from each answer. "
                             "On by default in parallel mode; use --no-schema for prose only")
    parser.add_argument("--schema-file", metavar="FILE",
                        help="use your own schema instead of the built-in one: a JSON object of "
                             "field -> type name or example value (implies --schema)")
    parser.add_argument("--schema-repairs", type=int, default=1, metavar="N",
                        help="retries allowed when a structured block fails validation (default: 1)")
    parser.add_argument("--synthesizer", default="claude", choices=["claude", "codex", "none"],
                        help="who writes the final answer; 'none' prints both sides raw (default: claude)")
    parser.add_argument("--profile", default="software", choices=sorted(PROFILES),
                        help="software: cites files, hands over a repo, code-shaped lenses. "
                             "general: no repo, no code vocabulary - use this for anything "
                             "that is not a codebase (default: software)")
    parser.add_argument("--no-personas", action="store_true",
                        help="drop both lenses entirely, so the two get identical prompts")
    parser.add_argument("--repo", default=".", help="directory both may read, read-only (default: cwd)")
    parser.add_argument("--context", action="append", metavar="FILE",
                        help="file whose contents go into BOTH prompts verbatim. Repeatable. "
                             "May be a quoted glob: --context 'docs/*.md'. "
                             f"{CONVENTION_FILE} in --repo is included automatically")
    parser.add_argument("--add-dir", action="append", metavar="DIR",
                        help="extra directory both may read. Repeatable")
    parser.add_argument("--out", help=f"transcript directory (default: {DEFAULT_OUT})")
    parser.add_argument("--claude-bin", default="claude", help="path to the claude CLI")
    parser.add_argument("--codex-bin", help="path to the codex CLI (auto-detected)")
    # Both default to empty: inherit whatever each CLI is already configured with
    # (~/.claude/settings.json, ~/.codex/config.toml). Forcing a model here would
    # silently override a deliberate choice like "opus[1m]".
    parser.add_argument("--claude-model", default="",
                        help="model for Claude Code, e.g. fable, opus, sonnet, haiku, "
                             "claude-fable-5, 'opus[1m]' (default: your Claude Code setting)")
    parser.add_argument("--codex-model", default="",
                        help="model for Codex, e.g. gpt-5.6-sol (default: your ~/.codex/config.toml)")
    parser.add_argument("--claude-effort", default="", metavar="LEVEL",
                        choices=["", "low", "medium", "high", "xhigh", "max"],
                        help="reasoning effort for Claude Code: low, medium, high, xhigh, max "
                             "(default: your Claude Code setting)")
    parser.add_argument("--codex-effort", default="", metavar="LEVEL",
                        help="reasoning effort for Codex, e.g. low, medium, high "
                             "(default: your ~/.codex/config.toml)")
    parser.add_argument("--timeout", type=int, default=900, help="per-call timeout in seconds")
    parser.add_argument("--quiet", action="store_true", help="only print the final answer")
    parser.add_argument("--dry-run", action="store_true", help="print the commands and prompts, invoke nothing")
    parser.add_argument("--fake", action="store_true", help="run the whole flow with canned answers, zero calls")
    parser.add_argument("--status", action="store_true",
                        help="report where transcripts live, how many there are and their size, then exit")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)

    if args.status:
        out_dir = Path(args.out).expanduser() if args.out else DEFAULT_OUT
        print(runs_summary(out_dir, with_size=True))
        try:
            import sessions

            rows = sessions.SessionStore().list()
            print(f"{len(rows)} panel conversation(s) in {sessions.sessions_dir()}")
            for row in rows[:8]:
                print(f"  {row['cid'][:8]}  gen {row['generation']}  "
                      f"{row['exchanges']} exchange(s), {row['in_context']} in context  "
                      f"{row['title'][:44]}")
        except Exception as exc:  # the CLI must not depend on the panel's store
            print(f"(conversation store unavailable: {exc})")
        warning = sync_warning(out_dir)
        print(f"WARNING: {warning}" if warning else "not in a cloud-synced folder")
        return 0

    question = args.question
    if question == "-" or (question is None and not sys.stdin.isatty()):
        question = sys.stdin.read()
    if not question or not question.strip():
        return _fail("no question given. Pass it as an argument, or use - to read stdin.")
    question = question.strip()

    repo = Path(args.repo).expanduser().resolve()
    if not repo.is_dir():
        return _fail(f"--repo is not a directory: {repo}")
    if args.rounds < 0:
        return _fail("--rounds cannot be negative")
    if args.turns < 1:
        return _fail("--turns must be at least 1")

    try:
        ctx = load_context(args.context, args.add_dir, repo)
    except DuetError as exc:
        return _fail(str(exc))
    add_dirs = tuple(ctx.add_dirs)

    profile = PROFILES[args.profile]
    personas_on = not args.no_personas
    fable = Speaker("Fable", "claude", args.claude_bin, args.claude_model,
                    load_persona("fable", profile.fable_persona, enabled=personas_on,
                                 profile=profile.name),
                    args.claude_effort, add_dirs)
    sol = Speaker("Sol", "codex", find_codex(args.codex_bin), args.codex_model,
                  load_persona("sol", profile.sol_persona, enabled=personas_on,
                               profile=profile.name),
                  args.codex_effort, add_dirs)

    dialogue = args.mode == "dialogue"

    asked_for_schema = args.schema is True or bool(args.schema_file)
    if dialogue and asked_for_schema:
        return _fail(
            "--schema is a parallel-mode feature.\n"
            "  Dialogue turns are meant to be a few sentences; demanding a full block\n"
            "  every turn fights that and bloats the history. Use --mode parallel for a\n"
            "  structured comparison, or drop --schema for a discussion."
        )
    # On by default in parallel mode, off in dialogue mode, unless overridden.
    schema_on = args.schema if args.schema is not None else not dialogue

    spec: dict[str, str] | None = None
    if schema_on and not dialogue:
        try:
            spec = load_schema(args.schema_file)
        except DuetError as exc:
            return _fail(str(exc))
    if args.schema_repairs < 0:
        return _fail("--schema-repairs cannot be negative")

    synth_calls = 0 if args.synthesizer == "none" else 1
    calls = (args.turns if dialogue else 2 + 2 * args.rounds) + synth_calls
    log = (lambda *_: None) if args.quiet else (lambda msg: print(msg, flush=True))
    opener, second = (fable, sol) if args.first == "fable" else (sol, fable)

    if args.dry_run:
        return _dry_run(opener, second, question, repo=repo, calls=calls,
                        dialogue=dialogue, turns=args.turns, spec=spec, context=ctx.block(profile),
                        profile=profile)

    if not args.fake:
        try:
            for speaker in (fable, sol):
                speaker.resolve()
        except DuetError as exc:
            return _fail(str(exc))

    synth_note = f" + synthesis by {args.synthesizer}" if args.synthesizer != "none" else " + no synthesis"

    log(f"duet: {fable.label} and {sol.label}")
    log(f"  question: {question if len(question) < 90 else question[:87] + '...'}")
    log(f"  profile:  {profile.name}"
        + ("" if personas_on else "   personas: off (identical prompts)"))
    if profile.show_repo:
        log(f"  reading:  {repo}")
    if ctx.files:
        log(f"  context:  {len(ctx.files)} file(s), {ctx.chars:,} chars, identical for both")
        for label, body in ctx.files:
            log(f"              {label} ({len(body):,})")
    elif args.context:
        log("  context:  none loaded")
    for note in ctx.warnings:
        log(f"  WARNING:  {note}")
    if ctx.add_dirs:
        log(f"  add-dir:  {', '.join(str(d) for d in ctx.add_dirs)}")
    warning = context_asymmetry(repo)
    if warning:
        log(f"  WARNING:  {warning}")
    if ctx.chars > CONTEXT_WARN_CHARS:
        log(f"  WARNING:  context is large; it is resent on every call ({calls} of them)")
    for speaker in (fable, sol):
        log(f"  {speaker.name + ':':<9} model={speaker.model or 'from your ' + speaker.kind + ' config'}"
            f"  effort={speaker.effort or 'from your ' + speaker.kind + ' config'}")
    if dialogue:
        log(f"  plan:     dialogue, {args.turns} alternating turns, {opener.name} opens"
            + synth_note + f" = {calls} call(s), sequential")
    else:
        log(f"  plan:     2 independent answers + {args.rounds} exchange(s)"
            + synth_note + f" = {calls} call(s)")
    if args.fake:
        log("  MODE:     --fake, canned answers, nothing is invoked")

    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    out_dir = Path(args.out).expanduser() if args.out else DEFAULT_OUT
    run_dir = out_dir / f"{stamp}-{slugify(question)}"
    log(f"  writing:  {run_dir}")
    synced = sync_warning(out_dir)
    if synced:
        log(f"  WARNING:  {synced}")

    shared = dict(
        context=ctx.block(profile),
        profile=profile,
        synthesizer=args.synthesizer,
        repo=repo,
        scratch=run_dir / ".scratch",
        timeout=args.timeout,
        fake=args.fake,
        log=log,
    )
    # Owned here, not inside the loops, so an interrupted run still has whatever
    # was completed before it died.
    transcript = Transcript(question=question, spec=spec)
    shared["transcript"] = transcript
    try:
        if dialogue:
            coro = discuss(opener, second, question, turns=args.turns, **shared)
        else:
            coro = converse(fable, sol, question, rounds=args.rounds,
                            spec=spec, repairs=args.schema_repairs, **shared)
        asyncio.run(coro)
    except (DuetError, KeyboardInterrupt) as exc:
        interrupted = isinstance(exc, KeyboardInterrupt)
        reason = "interrupted" if interrupted else str(exc)
        if transcript.turns:
            done = len(transcript.turns)
            transcript.note = f"INCOMPLETE - {reason} after {done} completed turn(s)"
            persist(transcript, run_dir, spec=spec)
            shutil.rmtree(run_dir / ".scratch", ignore_errors=True)
            print(f"duet: {reason}. Kept {done} completed turn(s): "
                  f"{run_dir / 'transcript.md'}", file=sys.stderr)
            return 130 if interrupted else 2
        return _fail(reason, code=130 if interrupted else 2)

    body = persist(transcript, run_dir, spec=spec)
    shutil.rmtree(run_dir / ".scratch", ignore_errors=True)

    if args.quiet:
        print((transcript.synthesis or transcript.turns[-1][1]).text)
    else:
        print("\n" + "=" * 72)
        if transcript.synthesis is not None:
            print(f"SYNTHESIS by {transcript.synthesis.speaker}")
            print("=" * 72 + "\n")
            print(transcript.synthesis.text)
        else:
            print("NO SYNTHESIS - both sides, unreconciled")
            print("=" * 72 + "\n")
            print(transcript.render())
        if spec is not None:
            print("\n" + "=" * 72)
            print("STRUCTURED COMPARISON")
            print("=" * 72 + "\n")
            print(build_comparison(transcript))
        print("\n" + "-" * 72)
        if transcript.note:
            print(f"ended early:  a speaker called {transcript.note}")
        print(f"transcript: {run_dir / 'transcript.md'}")
        print(f"runs:       {runs_summary(out_dir)}")
        if transcript.total_cost:
            note = " (notional - subscription plans are not billed per call)"
            print(f"reported:   ${transcript.total_cost:.4f}{note}")
    return 0


def _dry_run(
    first: Speaker,
    second: Speaker,
    question: str,
    *,
    repo: Path,
    calls: int,
    dialogue: bool,
    turns: int,
    spec: dict[str, str] | None = None,
    context: str = "",
    profile: Profile = SOFTWARE,
) -> int:
    print("DRY RUN - nothing will be invoked.\n")
    print(f"Profile: {profile.name}\n")
    if spec:
        print(f"Schema on: {', '.join(spec)}\n")
    if dialogue:
        print(f"Mode: dialogue. {turns} alternating turns, run one at a time, "
              f"{first.name} opens.")
    else:
        print("Mode: parallel. Both answer at once, then critique each other.")
    print(f"Would make {calls} call(s) total.\n")

    def first_prompt(speaker: Speaker, other: Speaker) -> str:
        if dialogue:
            return dialogue_prompt(speaker, question, repo=repo, other=other.name,
                                   history=[], turn=1, total=turns, context=context, profile=profile)
        return opening_prompt(speaker, question, repo=repo, other=other.name, spec=spec,
                              context=context, profile=profile)

    for speaker, other in ((first, second), (second, first)):
        try:
            argv, _, _ = speaker.command("PROMPT", cwd=repo, scratch=Path("/tmp"))
            shown = " ".join(argv)
        except DuetError as exc:
            shown = f"(cannot resolve: {exc.args[0].splitlines()[0]})"
        prompt = first_prompt(speaker, other)
        print(f"{speaker.label}")
        print(f"  {shown}")
        print(f"  first prompt: {len(prompt):,} chars on stdin (~{len(prompt) // 4:,} tokens)")
        if dialogue:
            print("  later turns grow as the history accumulates")
        print()

    print(f"{'Opening' if dialogue else 'Independent-answer'} prompt for {first.name}:\n")
    print("-" * 72)
    print(first_prompt(first, second))
    print("-" * 72)
    print("\nNothing was invoked. Drop --dry-run to run it.")
    return 0


def persist(transcript: Transcript, run_dir: Path, *, spec: dict[str, str] | None) -> str:
    """Write everything we have. Called on success *and* on interruption.

    A run that dies at turn four used to write nothing at all: the mkdir and the
    writes only happened after the whole coroutine returned, so a timeout, a
    DuetError or a Ctrl-C threw away every turn already paid for. One shared path
    means the partial case cannot drift from the complete one.
    """
    run_dir.mkdir(parents=True, exist_ok=True)
    body = transcript.render()
    (run_dir / "transcript.md").write_text(body, encoding="utf-8")
    for index, (stage, reply) in enumerate(transcript.turns, start=1):
        stem = f"{index:02d}-{slugify(stage)}-{reply.speaker.lower()}"
        (run_dir / f"{stem}.md").write_text(reply.text + "\n", encoding="utf-8")
        if reply.payload is not None:
            (run_dir / f"{stem}.json").write_text(
                json.dumps(reply.payload, indent=2) + "\n", encoding="utf-8"
            )
    if spec is not None:
        (run_dir / "comparison.md").write_text(build_comparison(transcript), encoding="utf-8")
    if transcript.synthesis is not None:
        (run_dir / "synthesis.md").write_text(
            transcript.synthesis.text + "\n", encoding="utf-8")
    return body


def runs_summary(out_dir: Path, *, with_size: bool = False) -> str:
    """How much has piled up. Count is cheap; size walks the tree, so it is opt-in."""
    if not out_dir.is_dir():
        return "no runs yet"
    dirs = [d for d in out_dir.iterdir() if d.is_dir()]
    text = f"{len(dirs)} run(s) in {out_dir}"
    if with_size:
        total = sum(f.stat().st_size for d in dirs for f in d.rglob("*") if f.is_file())
        text += f", {total / 1024:.0f} KB" if total < 1024 * 1024 else f", {total / 1048576:.1f} MB"
    return text


def _fail(message: str, code: int = 2) -> int:
    print(f"duet: {message}", file=sys.stderr)
    return code


if __name__ == "__main__":
    sys.exit(main())
