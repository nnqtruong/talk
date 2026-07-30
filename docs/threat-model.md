# Duet threat model (v0.1)

Five distinct boundaries, deliberately not collapsed into one "read-only"
badge. Language per the #9 review decision.

## 1. Filesystem: what a model-driven run can touch

- **Codex:** `--sandbox read-only` — an OS-enforced boundary (strength varies
  by platform) for commands the model runs.
- **Claude Code:** CLI *policy*, not an OS sandbox: `--tools Read,Glob,Grep`
  restricts the built-in toolset; `--allowedTools`/`--disallowedTools`
  (including WebSearch and Task) stay as an independent second mechanism.
- Residual: both CLIs themselves are trusted local software; a compromised CLI
  is out of scope.

## 2. Configuration: what can widen a run

- Claude runs pass `--strict-mcp-config` (no user/project MCP servers, however
  write-capable) and `--setting-sources ""` (no user/project/local settings or
  permission allowlists). **Fail closed:** a CLI missing any required flag
  refuses to run (`isolation-unsupported`), it never runs weaker.
- Residual (accepted, documented): managed/enterprise policy cannot be
  overridden by flags. Codex loads user config by default; Duet passes only
  read-only sandbox flags there and documents the residual surface rather than
  blindly adding `--ignore-user-config`, which would also drop the user's
  model choice.

## 3. Billing and identity: subscriptions only

- API-key environment variables are stripped twice (TypeScript supervisor and
  Python backend) so no child can authenticate outside the logged-in
  subscriptions. Enforced by argv/env tests, not by observation.
- Duet never reads, writes, or copies `~/.claude` or `~/.codex` credentials or
  settings; model/effort choices are per-run flags only.
- Claude session persistence is disabled (`--no-session-persistence`), so
  print-mode runs leave no resumable session data behind.

## 4. The webview: model output as hostile input

- Escape-first markdown rendering in the extension host; only
  p/h/ul/li/pre/code/strong/em/blockquote/a survive, links restricted to
  https. command:, javascript:, data:, file:, vscode: render as text.
- CSP: `default-src 'none'`, nonce-pinned single script, packaged
  `media/` as the only local resource root. No remote content.
- The webview sends intent ({send, stop, reset, forget, ready}) and applies
  ops; it can never supply a path, executable, or setting. Unknown messages
  are logged and dropped.

## 5. Data at rest

- Sessions live under the extension's `globalStorage`, never in the workspace
  or repository; unredacted, no retention automation (disclosed in
  `docs/privacy.md`).
- Stored failure reasons are bounded and credential-shaped strings are
  redacted (`sessions.clean_reason`). Routine logs carry no full prompts or
  answers.
- Cross-window writes are serialized by an advisory per-conversation lock;
  the second window is read-only for asking rather than a silent last-writer.

## Explicitly out of scope for v0.1

Provider-side data handling; compromise of the vendor CLIs or of VS Code
itself; formal certification; untrusted-workspace operation (the extension
does not activate there); remote/web VS Code.
