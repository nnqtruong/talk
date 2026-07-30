# Duet: what leaves your machine, and what stays

## What is sent, and to whom

When you ask a question, Duet sends — through the **locally installed** Claude
Code and Codex CLIs, to **both** Anthropic and OpenAI:

- your question;
- repository content the read-only speakers choose to read (software profile
  only, only from the folder you opened);
- context files you explicitly selected;
- up to the last **3 completed exchanges** of the same conversation — earlier
  discussion travels again with every new question;
- during critique/dialogue, **each provider's output is relayed to the other**.

Nothing is sent anywhere else. Duet has no servers, no telemetry, and makes no
HTTP calls of its own.

## Subscriptions only — no API keys

Both CLIs run on your existing logins (Claude Pro/Max, ChatGPT). Duet never
asks for, stores, or forwards an API key, and it **strips** `ANTHROPIC_API_KEY`,
`ANTHROPIC_AUTH_TOKEN`, `OPENAI_API_KEY`, and similar variables from every
process it starts — so a key sitting in your shell profile cannot silently
switch a conversation from your plan to per-token API billing.

## What is stored locally

Conversation history lives unredacted in VS Code's extension storage
(`globalStorage/…/sessions/`), one JSON file per conversation, until you delete
it (the Delete button, or removing the folder). There is no automatic
retention, pruning, or redaction. "Reset context" keeps history visible but
excludes it from future prompts; only Delete removes data.

## What the speakers can do

- Claude Code runs with its toolset restricted to Read/Glob/Grep, your personal
  settings and MCP servers excluded, and session persistence off. If the
  installed CLI cannot honor those flags, Duet refuses to run rather than run
  weaker.
- Codex runs under its read-only sandbox.
- Neither speaker can write files, run shell commands, or fetch the web
  through Duet. See `docs/threat-model.md` in the repository for boundaries
  and residual risks.

## Workspace trust

In untrusted (Restricted Mode) workspaces the extension does not activate: no
backend starts, nothing is read, nothing is sent.
