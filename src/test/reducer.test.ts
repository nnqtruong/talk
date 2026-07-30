import { test } from "node:test";
import * as assert from "node:assert/strict";
import type { BackendEvent } from "../protocol";
import { backendCrashed, beginAsk, initialState, reduce, Op, ViewState } from "../reducer";

const md = (t: string) => `<p>${t}</p>`;

function run(state: ViewState, events: BackendEvent[]): { state: ViewState; ops: Op[] } {
  const ops: Op[] = [];
  for (const event of events) {
    const result = reduce(state, event, md);
    state = result.state;
    ops.push(...result.ops);
  }
  return { state, ops };
}

test("happy path produces question, stream, message, terminal, idle", () => {
  let { state, ops } = (() => {
    const begun = beginAsk(initialState("c"), "r1", "why?");
    return { state: begun.state, ops: begun.ops };
  })();
  const result = run(state, [
    { event: "start", id: "r1", plan: "parallel, 1 exchange(s)" },
    { event: "stage", id: "r1", stage: "Independent answer", status: "both" },
    { event: "delta", id: "r1", speaker: "Fable", text: "Hel" },
    { event: "message", id: "r1", speaker: "Fable", stage: "Independent answer", text: "Hello" },
    { event: "done", id: "r1", status: "complete", calls: 2, cost: 0, seconds: 3 },
  ]);
  ops = [...ops, ...result.ops];
  assert.deepEqual(ops.map((o) => o.op),
    ["question", "status", "status", "stage", "delta", "message", "terminal", "status"]);
  assert.equal(result.state.activeRequest, null);
  assert.equal(result.state.phase, "idle");
});

test("duplicate terminal events are ignored", () => {
  const begun = beginAsk(initialState("c"), "r1", "q");
  const result = run(begun.state, [
    { event: "done", id: "r1", status: "complete", calls: 1, cost: 0, seconds: 1 },
    { event: "done", id: "r1", status: "failed", calls: 1, cost: 0, seconds: 1 },
  ]);
  const terminals = result.ops.filter((o) => o.op === "terminal");
  assert.equal(terminals.length, 1);
  assert.equal((terminals[0] as { status: string }).status, "complete");
});

test("stale request events cannot touch the transcript", () => {
  const begun = beginAsk(initialState("c"), "r2", "current");
  const result = run(begun.state, [
    { event: "delta", id: "r1", speaker: "Fable", text: "old ghost" },
    { event: "message", id: "r1", speaker: "Fable", stage: "s", text: "old" },
    { event: "stage", id: "r1", stage: "s", status: "old" },
  ]);
  assert.equal(result.ops.length, 0);
});

test("failed done carries reason into the terminal detail", () => {
  const begun = beginAsk(initialState("c"), "r1", "q");
  const result = run(begun.state, [
    { event: "error", id: "r1", speaker: "Fable", message: "Fable: provider died", code: "provider" },
    { event: "done", id: "r1", status: "failed", reason: "Fable: provider died", code: "provider", calls: 1, cost: 0, seconds: 2 },
  ]);
  const terminal = result.ops.find((o) => o.op === "terminal") as { status: string; detail: string };
  assert.equal(terminal.status, "failed");
  assert.match(terminal.detail, /provider died/);
  assert.ok(result.ops.some((o) => o.op === "speakerError"));
});

test("backend crash fails the in-flight request visibly", () => {
  const begun = beginAsk(initialState("c"), "r9", "q");
  const { state, ops } = backendCrashed(begun.state, "exit code 1");
  assert.equal(state.activeRequest, null);
  const terminal = ops.find((o) => o.op === "terminal") as { status: string };
  assert.equal(terminal.status, "failed");
});

test("attached renders history and load errors mark the tab read-only", () => {
  const result = run(initialState("c"), [
    { event: "attached", generation: 2, title: "t", inContext: 1, loadError: "file unreadable",
      exchanges: [{ generation: 2, question: "q", replies: [["Fable", "a"]], status: "complete", at: "" }] },
  ]);
  assert.ok(result.ops.some((o) => o.op === "history"));
  assert.equal(result.state.readOnlyReason, "file unreadable");
});

test("queued shows position and reset draws a boundary", () => {
  const begun = beginAsk(initialState("c"), "r1", "q");
  const result = run(begun.state, [
    { event: "queued", id: "r1", position: 2 },
    { event: "reset", generation: 3 },
  ]);
  const status = result.ops.find((o) => o.op === "status" && (o as { phase: string }).phase === "queued");
  assert.ok(status && (status as { text: string }).text.includes("position 2"));
  assert.ok(result.ops.some((o) => o.op === "resetBoundary"));
  assert.equal(result.state.generation, 3);
});

test("unknown events are ignored (forward compatibility)", () => {
  const result = run(initialState("c"), [{ event: "hologram", id: "r1", data: 42 }]);
  assert.equal(result.ops.length, 0);
});
