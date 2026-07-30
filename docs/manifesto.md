# Manifesto

duet exists so two models can disagree in front of you without either one being
flattened into the other's framing. That makes the transcript the product — and a
transcript that looks finished when it isn't is the worst thing this tool can
produce. Everything below follows from that.

None of these are aspirations. Each one is a rule we broke first and wrote down
afterward.

## 1. Check the world before you name it

We spent eight turns designing a four-state auth badge — Checking, Ready, Action
required, Suspect — plus a dispatcher stop and a Suspect/Action-required
distinction, before running the two commands that would tell us what either CLI
actually emits when auth has expired, and whether credentials ever escape `HOME`.
Thirty seconds of work, sitting underneath every state we had just named.

Observation is not a validation pass at the end of design. It is step one, because
vocabulary invented ahead of it encodes the guess in a name, and names outlive the
guessing. A state called *Suspect* is a permanent monument to one afternoon's
uncertainty about exit codes.

## 2. Fixtures come from reality, or they are your guesses with a filename

The first ordering we agreed on put "record fixtures" before "inspect real auth
failures." That is backwards, and it fails the same way hard-coded remediation text
fails: a synthesized fixture freezes what we *assumed* the exit code and stderr
would be, then passes forever, in both directions, while the real CLI does
something else entirely.

Capture first — logged-in, logged-out, expired, timeout — recording exit code,
stdout, stderr, and whether the payload parsed. Freeze fixtures from that. Never
from imagination.

## 3. Every user-facing state is a bill you pay for years

Suspect was invented to hold *our* uncertainty, not the user's. Tracking it is
legitimate; showing it is not. Each state that reaches the UI is two fixtures, a
test path, a string someone translates, and a branch someone maintains long after
everyone who argued about it has moved on.

Three states ship: Checking, Ready, Action required. Suspect survives as an
internal diagnostic reason attached to Action required. Diagnostics are cheap.
Vocabulary is not.

## 4. Step one is whatever still earns its keep if the feature is cancelled tomorrow

That is the test. Not "what unblocks the most work" and not "what is most
interesting" — what remains valuable when the thing it was scaffolding for gets
dropped. A correctness fix in the failure path passes. A badge state machine does
not.

Applied honestly, this test reorders most plans.

## 5. Silence is the failure worth fearing

The live defect in this repo, found while chasing something else, is not a crash.
`serve.py:277` stores every webview exchange with
`interrupted=conv.cancel.is_set()` — but a `DuetError` caught at `serve.py:265` is
a dead child, not a cancel, so the flag lands `False`. The CLI marks that exact
same run `INCOMPLETE - <reason> after N completed turn(s)` and exits 2
(`duet.py:1672-1683`). The webview files it as a finished exchange.

Then `sessions.prompt_exchanges` filters on precisely that flag
(`sessions.py:200`), so an auth-killed half-exchange becomes context for the next
question — handed to both speakers as if they had finished saying it.

No error. No crash. Two models reasoning carefully from a truncated exchange they
believe is whole. That is the worst failure class available here, it outranks every
badge state, and it is invisible in exactly the way a tool whose output is a
conversation cannot afford.

## 6. One behavior, one contract — however many surfaces

There is one `create_subprocess_exec` (`duet.py:236`) with three `raise` sites
hanging off it (`duet.py:263`, `285`, `304`). One handler covers the CLI
(`duet.py:1672`). `serve.py` has four separate `except duet.DuetError` sites (214,
242, 265, 585) and calls `persist()` from none of them. That gap is not an
oversight in one line; it is what happens when a behavior is implemented per
surface instead of specified once.

The fix is not "both call the same function." The two paths write to genuinely
different stores — a run directory and a session record — and a shared writer would
be a wrapper around two unrelated writes. The contract is *semantic*: every path
that loses a child mid-run sets the incomplete marker. Collapsing the three child
outcomes into one structured result — parsed response, timeout, failed exit with
stderr — is what gives that contract something to read from.

## 7. Record what you cannot reproduce

You cannot burn a quota on demand. So the dominant long-run failure mode is the one
you will never have a fixture for, if fixtures require reproduction.

Therefore: log sanitized exit code, stdout, stderr, parseability, agent, and turn
into the run directory on *every* nonzero child exit, always on. The first real
quota event in ordinary use becomes the regression fixture retroactively. Design
for the signature you have not seen yet, because on day one you will not have seen
it.

## 8. Say who verified it

The load-bearing claim in this whole line of work — `serve.py:277` feeding
`sessions.py:200` — was traced by one speaker and accepted by the other on report.
That is a legitimate way to move fast and a bad thing to leave unlabeled, because a
single-source claim carried into a plan becomes an assumption nobody remembers
making.

So: mark what one party checked. Mark what nobody checked. Write down what would
settle it. When a claim turns out to be wrong, correct it in the open and keep
going — mid-conversation, we called the partial-transcript loss a live defect and
made it step one; it was already built and shipping (`persist()` at
`duet.py:1769`), and chasing it is what surfaced the real gap. The retraction cost
one paragraph and bought the actual finding.

## 9. Agreement is not evidence

Two models is diversity, not a quorum. Both can be confidently wrong about the same
thing and the transcript will read like corroboration. This is why parallel mode's
first round is byte-identical prompts in separate processes; why the synthesizer is
labeled a participant rather than a judge; why "what we agreed on" is structurally
separated from "what we did not"; and why `--synthesizer none` exists for the runs
that matter.

A convergence you did not engineer the independence of tells you nothing.

## 10. Unsolved is fine to ship. Pretending is not

Nothing prunes old runs. Retention is unsolved, not solved, and the README says so
in those words. Transcripts default to `~/.local/share/duet/runs/` rather than next
to the code because they accumulate whatever you happened to discuss with no
redaction step — so in a synced checkout the convenient default would replicate
every run to the cloud without anyone choosing it. The sensitive case fails closed;
sharing a run is a deliberate `--out`.

Nothing here can write to your code. Codex runs `--sandbox read-only`, Claude Code
runs `--allowedTools Read,Glob,Grep` with an explicit denylist. There is no write
path in this tool at all — not a guarded one, not a configurable one.

Name the gaps in the same voice you name the features. A limitation you documented
is a decision; one you glossed is a trap.

## 11. A question that stops being mentioned is still open

The credential-scope check — does anything leave `HOME`? — was raised in the first
turn of that design conversation and quietly fell out of every ordering afterward.
Nobody disagreed with it. Nobody dropped it on purpose. It just stopped coming up,
which reads exactly like resolution and is not.

Consensus by attrition is the failure mode of any long conversation, human or
otherwise. Open questions get carried forward explicitly or they get answered. They
do not get to expire.

---

## The ledger

What this repo has not verified, stated plainly, as of this writing:

- Whether either CLI emits a **distinguishable signal on expired auth** at all. The
  entire detection layer sits on this and it is unchecked. If expired auth exits 0
  with a plausible error in stdout, no exit-code contract helps and detection has to
  become a content check — which reorders everything downstream, including whether
  three states is the right shape.
- Whether **credentials stay inside `HOME`**. See principle 11.
- Whether `interrupted` is the **only** flag gating `sessions.prompt_exchanges`, and
  whether `serve.py` sets an incomplete marker on some path not yet found.
- That **quota exhaustion is the dominant long-run failure mode**. Asserted, not
  measured.
- Whether the webview and CLI paths **share a run directory** at all, or only appear
  to.
- The **session-store schema and migration** for records written before the
  incomplete marker existed. Current position: default legacy records to complete,
  forward-only, and log a one-time count of how many predate the marker. Excluding
  unmarked records would discard all real history to guard against a bounded set of
  already-written runs; the count tells you the blast radius, and if it is small,
  clean those by hand.

Line numbers reflect the code as read on 2026-07-29.

---

# Setting model, effort, profile and lenses

duet does not pick models. It uses whatever each CLI is already configured with,
unless you override it for one run.

## The short version

```bash
python3 duet.py --claude-model fable --claude-effort max \
                --codex-model gpt-5.6-sol --codex-effort high \
                "your question"
```

Every run prints what it resolved, so you never have to guess:

```
Fable:    model=fable  effort=max
Sol:      model=gpt-5.6-sol  effort=high
```

If a line says `from your claude config` / `from your codex config`, duet passed no
flag and the CLI used its own setting.

## Where the defaults live

These two files are the source of truth. **The VS Code chat-box pickers write to
them**, which is why changing the model in the chat box also changes what duet
does on the next run.

| | File | Keys |
| --- | --- | --- |
| Fable (Claude Code) | `~/.claude/settings.json` | `"model"`, `"effortLevel"` |
| Sol (Codex) | `~/.codex/config.toml` | `model`, `model_reasoning_effort` |

Check them any time:

```bash
grep -E '"(model|effortLevel)"' ~/.claude/settings.json
grep -E '^(model|model_reasoning_effort)' ~/.codex/config.toml
```

### Yours, right now

```
~/.claude/settings.json   "model": "opus[1m]",  "effortLevel": "xhigh"
~/.codex/config.toml      model = "gpt-5.6-sol", model_reasoning_effort = "low"
```

**Sol is on `low` and Fable is on `xhigh`.** That is almost certainly why Sol's
answers have been thinner — 100 words to Fable's 591, 2 reasoning points to 6, and
confidence that barely moves. See [Making it a fair fight](#making-it-a-fair-fight).

## Fable (Claude Code)

**Model** — an alias or a full name:

| Alias | |
| --- | --- |
| `fable` | latest Fable |
| `opus` | latest Opus |
| `sonnet` | latest Sonnet |
| `haiku` | latest Haiku |

Full names work too: `claude-fable-5`, `claude-opus-5`. So do context variants:
`opus[1m]` for the 1M-token window.

**Effort** — `low`, `medium`, `high`, `xhigh`, `max`.

**Three ways to change it:**

1. **This run only** — `--claude-model fable --claude-effort max`
2. **In the VS Code chat box** — `/model` to switch model. This persists to
   `settings.json`, so duet picks it up next run.
3. **Permanently** — edit `~/.claude/settings.json`:

   ```json
   { "model": "opus[1m]", "effortLevel": "xhigh" }
   ```

> Note: `--claude-model opus` and `--claude-model 'opus[1m]'` are different. The
> plain alias drops you to the standard context window. If you have deliberately
> chosen `opus[1m]`, pass no `--claude-model` at all and let duet inherit it.

## Sol (Codex)

**Model** — whatever your account offers, e.g. `gpt-5.6-sol`. duet does not
validate it; Codex will reject an unknown name.

**Effort** — `low`, `medium`, `high`. Codex has no effort *flag*, so duet passes
it as a config override: `-c model_reasoning_effort="high"`.

**Three ways to change it:**

1. **This run only** — `--codex-model gpt-5.6-sol --codex-effort high`
2. **In the VS Code chat box** — use the model/effort picker in the composer. It
   writes to `~/.codex/config.toml`.
3. **Permanently** — edit `~/.codex/config.toml`:

   ```toml
   model = "gpt-5.6-sol"
   model_reasoning_effort = "medium"
   ```

**Named profiles** are handy if you switch often. Create
`~/.codex/deep.config.toml`:

```toml
model_reasoning_effort = "high"
```

Then `--codex-model` still works normally, and you can reach the profile directly
with `codex exec -p deep` outside duet. (duet has no `--codex-profile` flag yet —
say the word if you want one.)

## Making it a fair fight

This is the one thing worth getting right. If the two speakers run at different
effort, the comparison stops being about the models and starts being about your
settings — and the better-resourced one looks smarter for no good reason.

Your current split (`xhigh` vs `low`) is a big gap. Level it:

```bash
python3 duet.py --claude-effort high --codex-effort high "your question"
```

Then look at `comparison.md`. If Sol still produces far fewer reasoning points and
assumptions, that is a real difference between the models. Until effort is
matched, you cannot tell the two explanations apart.

## Checking what actually ran

Three places, cheapest first:

```bash
python3 duet.py --dry-run "q"        # exact command lines, invokes nothing
```

The header of every run:

```
Fable:    model=opus[1m]  effort=xhigh
Sol:      model=from your codex config  effort=high
```

And the transcript, which records the model each turn actually used:

```
## Independent answer - Fable
_51s, $0.1147, claude-opus-5_
```

If the transcript names a different model than you expected, the flag did not
apply — check for a typo in the alias.

## Recipes

**Fair comparison** — matched effort, no synthesis, read both sides raw:

```bash
python3 duet.py --claude-effort high --codex-effort high --synthesizer none "..."
```

**Cheap sanity check** — low effort, no exchange, 2 calls:

```bash
python3 duet.py --claude-effort low --codex-effort low --rounds 0 --synthesizer none "..."
```

**Deep on a hard decision** — max effort, two exchanges:

```bash
python3 duet.py --claude-effort max --codex-effort high --rounds 2 "..."
```

**Same model, different personas** — isolates the persona effect from the model
effect, though you lose the cross-model diversity that is the point of duet:

```bash
python3 duet.py --claude-model opus --codex-model gpt-5.6-sol --claude-effort high --codex-effort high "..."
```

## Cost

Effort is the biggest lever on allowance use. Both plans are subscription-based,
so nothing is billed per call — but `max` on a 5-call run consumes far more of your
rate limit than `low`. duet prints a `reported: $x.xxxx` figure from Claude Code;
that is a **notional** equivalent, not a charge.

Use `--fake` or `--dry-run` freely while you are still deciding what to ask. Both
make zero calls.


## Profiles: asking about things that are not code

duet started as an architecture committee, and its default prompts show it. The
`software` profile tells both speakers to cite `file.py:120`, to argue "from the
code", and hands them your repository. Ask it how to build a drone and they will
dutifully grep your repo first — which is exactly what happened here:

> Fable: *"I checked the repo first — `grep -i eiffel|effel|tower` returns nothing"*
> Sol: *"I'll inspect the repository for any project-specific meaning"*

That is the harness narrowing the question, not the models.

```bash
python3 duet.py --profile general "How do I build a drone?"
```

| | software (default) | general |
| --- | --- | --- |
| Repository handed over | yes | no |
| How to ground a claim | cite `file.py:120` | name a measurement, standard, datasheet, regulation… |
| Argue from | "the code" | "what you actually know" |
| Fable's lens | boundaries, load, dependencies, on-call | boundaries, failure under stress, safety and regulatory, cost to run |
| Sol's lens | existing code, seams, migration, shipping | parts and materials, steps in order, difficult joins, what test proves it |

The two **lenses survive the switch**, because they were never really about
software: one asks what breaks and who deals with it, the other asks what it takes
to actually build the thing. For a drone that is a genuinely useful split.

In the chat: `/profile general`. In the panel: the `software`/`general` dropdown.

### Per-profile persona files

`personas/fable.md` and `personas/sol.md` apply to the **software** profile only —
they are written in code vocabulary. For the general profile, create
`personas/general-fable.md` and `personas/general-sol.md`; without them the
built-in domain-neutral lenses are used.

## Lenses off: the purest comparison

```bash
python3 duet.py --profile general --no-personas "How do I build a drone?"
```

Both speakers get **byte-identical prompts** — no lens at all. Any difference in
the answers is then the two models, not something you told them to be. Worth
running once against the same question with lenses on: it shows how much of the
difference you have been attributing to "Claude vs Codex" is actually your own
prompt.

In the chat: `/persona off`. In the panel: `lenses off`.
