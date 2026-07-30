# Duet backend protocol v1 — DRAFT

Status: **draft**. This document is canonical, but the immutability promise
starts only when #10's integration tests pass against the first real consumers
(#6 ask/stream/cancel, #7 probe/setup, #8 attach/reset/forget/sessions). Until
then, revisions are coordinated through those stories.

Transport: one JSON object per line ("JSONL"), UTF-8, both directions, over the
backend process's stdin/stdout. **stdout carries protocol only**; every
diagnostic goes to stderr. The backend is spawned as
`python -X utf8 -B -u serve.py [--fake] [--claude-bin P] [--codex-bin P]
[--data-root DIR]` with `PYTHONUTF8=1`, `PYTHONIOENCODING=utf-8`, and
`PYTHONDONTWRITEBYTECODE=1` in its environment.

Fixtures under `tests/fixtures/*.jsonl` are captured from the running fake
backend by `scripts/capture_fixtures.py` — regenerate them after any protocol
change; never edit them by hand.

## Handshake

The first stdout line is always:

```json
{"event": "ready", "protocolVersion": 1, "protocolStatus": "draft",
 "backendVersion": "0.1.0", "capabilities": ["ask", "..."], "fake": false,
 "providers": {
   "claude": {"path": "/resolved/claude", "version": "2.1.72 (Claude Code)",
              "isolationMissing": [], "auth": {"supported": true, "loggedIn": true, "method": "claude.ai"}},
   "codex":  {"path": "/resolved/codex", "version": "codex-cli 0.146.0",
              "auth": {"supported": false}}},
 "cwd": "...", "dataRoot": "...", "sessionsDir": "...", "syncWarning": ""}
```

`providers.*.path`/`version` name the binary **this backend will spawn** — dev
machines demonstrably carry several CLI versions at once. `auth` is advisory: a
reported login state never proves the next request will succeed. A non-empty
`claude.isolationMissing` means asks will fail closed with code
`isolation-unsupported`. In `--fake` mode no external process is executed and
provider fields are empty stubs. A client must reject a `protocolVersion` it
does not support. Unknown fields anywhere must be ignored (forward
compatibility).

## Requests

Every request is `{"cmd": ...}` plus fields below. `id` is a client-chosen
correlation value (string or number), echoed on every response that answers the
request. `conversationId` scopes state to one tab; it defaults to `"default"`.

| cmd | fields | responds with |
| --- | --- | --- |
| `ask` | `id` (required), `conversationId`, `question`, `settings` | lifecycle events, then exactly one `done` |
| `cancel` | `id` (optional), `target` = ask id (optional), `conversationId` | `cancelAck`; possibly the target's `done` |
| `attach` | `id`, `conversationId` | `attached` |
| `reset` | `id`, `conversationId` | `reset` |
| `forget` | `id`, `conversationId` | `forgotten` |
| `sessions` | `id` | `sessions` |
| `probe` | `id` | `ready` payload again, with `id` |
| `ping` | `id` | `pong` |

`settings` (all optional): `mode` `parallel|dialogue`, `profile`
`software|general`, `personas` bool, `rounds` 0–8, `turns` 1–24, `first`
`fable|sol`, `synthesizer` `claude|codex|none`, `schema` bool, `repo` path
(required for `software`), `context` list of file patterns, `claudeModel`,
`claudeEffort` `low|medium|high|xhigh|max`, `codexModel`, `codexEffort`,
`timeout` 30–3600 seconds. Invalid values fail the ask with
`done(failed, code: "invalid-settings")` — they are never silently clamped.

## Ask lifecycle

Accepted asks run one at a time; the queue is FIFO across conversations.

1. `queued` `{id, position}` — only if another ask is active/queued.
   `position` counts **asks** ahead only, never session commands.
2. `start` `{id, calls, plan, profile, personas, fable: {...}, sol: {...}}`
3. Per stage: `stage` `{id, stage, status}`, then per speaker `delta`
   `{id, speaker, text}` (Claude streams tokens; Codex text may arrive only in
   the final message — real asymmetry, not a bug), then `message`
   `{id, speaker, stage, text, narration, full, cost, model, tokens}`.
4. `error` `{id, code, message, speaker?}` — **informational, never terminal**.
5. Exactly one `done`
   `{id, status: "complete"|"cancelled"|"failed", reason?, code?, calls, cost, seconds}`.

**Terminal rule:** `done` is the only terminal event, and every accepted ask
emits exactly one, on every path: success, user cancel, provider failure,
missing CLI (`missing-cli`), isolation failure (`isolation-unsupported`),
invalid request/settings, persistence failure (`persistence`), internal error
(`internal`). Status causality: the first cause wins — a provider failure
observed before a Stop is `failed` even though the sibling speaker was wound
down internally; a Stop observed first is `cancelled`.

## Cancellation

`cancel` targets the ask id in `target` (or, with no `target`, the active ask
of `conversationId`). Every cancel gets a `cancelAck`
`{id?, target, result: "signalled"|"alreadyTerminal"|"notFound"}` — never
silence. Cancelling a *queued* ask emits its `done(cancelled)` immediately;
when its turn arrives the dispatcher discards it silently. Cancelling one
queued ask does not poison later asks on the same conversation.

## Sessions

`attached` returns `{id?, conversationId, restored, generation, title,
exchanges, inContext, loadError?}`. `exchanges` entries carry a resolved
`status`; only `complete` exchanges of the current generation are prompt
context (`inContext` counts them). `loadError` means the stored file exists but
is unreadable — the tab is display-only until the next write, which preserves
the original as `<cid>.unreadable-<ts>.json.bak` rather than overwriting it.
`reset` advances `generation` (a boundary, not a delete); `forget` deletes.
The backend record is authoritative: clients send a `conversationId` and render
what comes back; client state never decides what enters a prompt.

## Ordering

Guaranteed **per correlated request**: `queued?` → `start` → stages/deltas/
messages/errors → `done`; within one `(speaker, stage)` deltas are in order and
precede that speaker's `message`. Not guaranteed: interleaving across different
requests, conversations, and session events — events from concurrently
serviced commands may appear between any two events of a running ask. Clients
route by `id` + `conversationId`, not by position.

## Errors outside asks

`{"event": "error", "code": "bad-json"|"bad-request"|"unknown-command",
"message": "...", "id"?}` — the server never exits on malformed input. Clean
shutdown is EOF on stdin; the process exits 0.

## Subscriptions only

The backend strips `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`,
`OPENAI_API_KEY`, and friends from every child environment
(`duet.subscription_env`). Both CLIs authenticate through their own logins;
there is no API-key path, so a run can never silently switch from the user's
plan to per-token billing. Claude runs additionally pin
`--tools Read,Glob,Grep --strict-mcp-config --setting-sources ""
--no-session-persistence` plus the allow/deny pair, and refuse to run
(`isolation-unsupported`) on a CLI that lacks any of those flags.
