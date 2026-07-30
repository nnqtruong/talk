# Duet: Agents Committee — Fable × Sol in VS Code

Ask one question, get two independent minds: **Fable** (Claude Code) and
**Sol** (Codex) answer separately, then critique each other — live, in a VS
Code tab. Runs entirely on your existing **Claude Pro/Max and ChatGPT
subscriptions** through their local CLIs. **No API keys, ever**: Duet never
asks for one, and actively strips key variables from every process it starts
so nothing can silently bill outside your plans.

> Why two models? So neither one gets flattened into the other's framing. The
> reasoning behind Duet's rules lives in [docs/manifesto.md](docs/manifesto.md).

## Requirements

| What | Why |
| --- | --- |
| VS Code Desktop 1.90+ (macOS, Windows, Linux) | v0.1 is desktop-only — no vscode.dev, no Remote/SSH/Containers |
| Python 3.10+ | runs the bundled backend (standard library only) |
| [Claude Code](https://claude.com/claude-code) CLI, logged in | Fable, on your Claude subscription |
| Codex CLI, logged in (`codex login`) | Sol, on your ChatGPT subscription — ships inside ChatGPT.app and the VS Code ChatGPT extension |

## Install

**From the Marketplace** (once the first publish lands): search
“Duet: Agents Committee” in the Extensions view, or
`code --install-extension nnqtruong.duet-conversations`.

**From a release VSIX:**

1. Download the `.vsix` and `SHA256SUMS.txt` from the
   [GitHub Releases page](https://github.com/nnqtruong/talk/releases). Verify:
   `shasum -a 256 -c SHA256SUMS.txt`.
2. VS Code → Extensions view → “···” menu → **Install from VSIX…** — or
   `code --install-extension duet-conversations-<version>.vsix`.
3. Run **Duet: Check Setup** from the Command Palette. It reports exactly
   three states — Checking, Ready, Action required — with the detected
   Python, Claude, and Codex paths *and versions* (machines often carry more
   than one install; Duet shows the ones it will actually use).
4. Run **Duet: Open Conversation** and ask something. With a folder open and
   the `software` profile, both speakers may read it (read-only); with
   `duet.profile: general`, no folder is needed and no repository is read.

To upgrade, install the newer VSIX over the old one. To roll back, install the
older VSIX the same way. To uninstall, remove the extension from the
Extensions view; stored conversations remain in extension storage until you
delete them (Delete button per conversation, or remove the storage folder).

## What to expect

- **Parallel mode** (default): both answer independently, then exchange
  critiques for `duet.rounds` rounds. **Dialogue mode**: turn-taking
  conversation. Optional synthesis by either speaker.
- Fable streams token by token; Sol usually lands complete. That asymmetry is
  real (Codex does not stream deltas) and is shown honestly.
- One run at a time per window: other tabs queue and say so.
- Stop cancels the exact run in the active tab. Cancelled/failed runs stay
  visible but are **never** fed back into later prompts.
- Conversations survive window reloads; **Reset context** starts a fresh
  prompt context while keeping the transcript; **Duet: Restore Conversation**
  reopens stored ones.

## Privacy, in one paragraph

Your question, whatever the read-only speakers read from the folder you
opened, your selected context files, and up to the last 3 completed exchanges
of that conversation go to **both** Anthropic and OpenAI via their local
CLIs, on your logins; each provider's output is shown to the other during
critique. Transcripts are stored unredacted in local extension storage until
you delete them. No telemetry, no other network calls. Details and the trust
boundary: [docs/privacy.md](docs/privacy.md).

## Troubleshooting

- **Action required: Python** — install Python 3.10+ or point
  `duet.pythonPath` at one.
- **Action required: Claude Code / Codex not found** — install it, or set
  `duet.claudePath` / `duet.codexPath`. Codex often lives at
  `/Applications/ChatGPT.app/Contents/Resources/codex`.
- **Claude lacks required isolation flags** — your Claude CLI is too old for
  the read-only guarantees Duet enforces; update it. Duet fails closed rather
  than run with weaker isolation.
- **A run fails with the provider's own message** (e.g. *“Invalid API key ·
  Please run /login”*) — the CLI's session expired; log in again in that CLI.
  Login checks in Check Setup are advisory: only a real run proves access.
- **“used by another VS Code window”** — the same conversation is open
  elsewhere; it is read-only here until that window's run ends.
- **A newer CLI misbehaves** — Duet's release notes state which CLI versions
  each release was actually exercised with (observed compatibility, not a
  support contract). Collect a diagnostic from the Duet output channel; it
  contains stderr and event shapes but no full prompts.

## Known limitations (v0.1)

Desktop VS Code only; external Python and vendor CLIs required; one ask at a
time (serialized queue); Codex does not stream; history is stored locally and
unredacted with no retention automation; Marketplace installs auto-update,
VSIX installs do not.

## License and contributing

MIT — see [LICENSE](LICENSE). If something breaks or could be better, please
[open an issue](https://github.com/nnqtruong/talk/issues); that is the front
door for improvements.

## Development

```
npm ci
npm run check        # typecheck + bundle
npm run test:unit    # TypeScript suite (includes live --fake backend tests)
npm run test:py      # Python protocol/session suite (zero model calls)
DUET_FAKE=1          # + Extension Development Host = canned answers, no calls
npm run package:vsix && npm run audit:vsix
```

Backend contract: [docs/protocol-v1.md](docs/protocol-v1.md). The engineering
ledger this project grew from: [docs/manifesto.md](docs/manifesto.md). The
terminal UI (`chat.py`) and scripted runner (`duet.py`) still work standalone.
