# Changelog

## 0.1.0 — unreleased

First installable VS Code extension build (private beta).

- Conversation webview: parallel and dialogue modes, live streaming for
  Fable, honest whole-message rendering for Sol, per-tab queueing, Stop,
  reset boundaries, restore after reload.
- Backend protocol v1 (draft): single-terminal status model
  (complete/cancelled/failed), cancel acknowledgements, versioned handshake
  reporting the exact resolved CLI paths and versions.
- Subscriptions only: API-key environment variables are stripped from every
  spawned process; Claude runs are pinned read-only and isolated from user
  settings/MCP servers (`--tools`, `--strict-mcp-config`,
  `--setting-sources ""`, `--no-session-persistence`) and fail closed on CLIs
  that cannot honor those flags; Codex keeps its read-only sandbox.
- Setup diagnostics (Checking / Ready / Action required) with advisory
  login-state checks — a reported login never claims a paid run was proven.
- Privacy: first-run disclosure (including history re-send and
  cross-provider relay), Workspace Trust required, unredacted local storage
  documented, threat model in-repo.
- CI: fake-backend protocol suite (Python), unit + live supervisor suite
  (TypeScript), Windows/macOS/Linux matrix, VSIX content audit with a
  tamper-detection self-check.

Exercised with: Claude Code 2.1.72 and the codex-cli each release is tested
against (see release notes for exact versions — observed compatibility, not a
supported range).

Owner decisions still pending before release: publisher identity, display
name, icon, license/distribution policy (issue #1).
