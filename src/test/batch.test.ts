import { test } from "node:test";
import * as assert from "node:assert/strict";
import { DeltaBatcher, FlushedDelta } from "../batch";

function manual() {
  const flushed: FlushedDelta[] = [];
  let scheduled: (() => void) | undefined;
  const batcher = new DeltaBatcher(
    (d) => flushed.push(d), 40,
    (fn) => { scheduled = fn; return 0 as unknown as ReturnType<typeof setTimeout>; },
    () => { scheduled = undefined; },
  );
  return { batcher, flushed, fire: () => scheduled?.() };
}

const d = (speaker: string, text: string, stage = "s1", requestId: string | number = "r1", conversationId = "c1"): FlushedDelta =>
  ({ conversationId, requestId, stage, speaker, text });

test("coalesces per stream and never mixes speakers or stages", () => {
  const { batcher, flushed, fire } = manual();
  batcher.add(d("Fable", "a"));
  batcher.add(d("Sol", "1"));
  batcher.add(d("Fable", "b"));
  batcher.add(d("Fable", "c", "s2"));
  batcher.add(d("Sol", "2"));
  fire();
  assert.deepEqual(flushed.map((f) => [f.speaker, f.stage, f.text]), [
    ["Fable", "s1", "ab"],
    ["Sol", "s1", "12"],
    ["Fable", "s2", "c"],
  ]);
});

test("flushRequest drains only that request, in arrival order", () => {
  const { batcher, flushed } = manual();
  batcher.add(d("Fable", "mine", "s1", "r1"));
  batcher.add(d("Fable", "other", "s1", "r2"));
  batcher.flushRequest("c1", "r1");
  assert.deepEqual(flushed.map((f) => f.text), ["mine"]);
  batcher.flushAll();
  assert.deepEqual(flushed.map((f) => f.text), ["mine", "other"]);
});

test("dispose flushes the final tail so it cannot vanish", () => {
  const { batcher, flushed } = manual();
  batcher.add(d("Sol", "last words"));
  batcher.dispose();
  assert.deepEqual(flushed.map((f) => f.text), ["last words"]);
});

test("conversations are isolated", () => {
  const { batcher, flushed } = manual();
  batcher.add(d("Fable", "tab1", "s1", "r1", "c1"));
  batcher.add(d("Fable", "tab2", "s1", "r1", "c2"));
  batcher.flushRequest("c1", "r1");
  assert.deepEqual(flushed.map((f) => [f.conversationId, f.text]), [["c1", "tab1"]]);
});

test("empty accumulations emit nothing", () => {
  const { batcher, flushed, fire } = manual();
  batcher.add(d("Fable", ""));
  fire();
  assert.equal(flushed.length, 0);
});
