/** Replay the process-captured protocol fixtures through the real reducer:
 *  every ask must reach exactly one terminal op and nothing may throw. This is
 *  the consumer-side half of #3's fixture contract and the parser-compat gate
 *  #10 runs in CI. */

import { test } from "node:test";
import * as assert from "node:assert/strict";
import * as fs from "node:fs";
import * as path from "node:path";
import { renderMarkdown } from "../markdown";
import type { BackendEvent } from "../protocol";
import { beginAsk, initialState, reduce, Op, ViewState } from "../reducer";

// Compiled location is <repo>/out-test/test/, so the repo root is two up.
const FIXTURES = path.join(__dirname, "..", "..", "tests", "fixtures");

interface FixtureLine {
  dir: "in" | "out";
  t: number;
  msg: Record<string, unknown>;
}

function load(name: string): FixtureLine[] {
  const raw = fs.readFileSync(path.join(FIXTURES, name), "utf-8");
  return raw.trim().split("\n").map((line) => JSON.parse(line) as FixtureLine);
}

for (const name of fs.readdirSync(FIXTURES).filter((f) => f.endsWith(".jsonl"))) {
  test(`fixture replay: ${name}`, () => {
    const lines = load(name);
    const states = new Map<string, ViewState>();
    const terminals = new Map<string, Op[]>();
    const asked: { id: string | number; cid: string }[] = [];

    const stateFor = (cid: string): ViewState => {
      let state = states.get(cid);
      if (!state) {
        state = initialState(cid);
        states.set(cid, state);
      }
      return state;
    };

    for (const line of lines) {
      if (line.dir === "in") {
        const msg = line.msg;
        if (msg.cmd === "ask" && msg.id !== undefined) {
          const cid = String(msg.conversationId ?? "default");
          asked.push({ id: msg.id as string | number, cid });
          const begun = beginAsk(stateFor(cid), msg.id as string | number, String(msg.question ?? ""));
          states.set(cid, begun.state);
        }
        continue;
      }
      const event = line.msg as BackendEvent;
      const cid = String(event.conversationId ?? "default");
      const { state, ops } = reduce(stateFor(cid), event, renderMarkdown);
      states.set(cid, state);
      for (const op of ops) {
        if (op.op === "terminal") {
          const key = `${cid}:${String((op as { requestId: unknown }).requestId)}`;
          terminals.set(key, [...(terminals.get(key) ?? []), op]);
        }
      }
    }

    // Every ask in the fixture reached exactly one terminal in the view.
    for (const { id, cid } of asked) {
      const key = `${cid}:${String(id)}`;
      assert.equal((terminals.get(key) ?? []).length, 1,
        `${name}: ask ${key} should produce exactly one terminal op`);
    }
    // And every conversation ends idle: no dangling in-flight request.
    for (const [cid, state] of states) {
      assert.equal(state.activeRequest, null, `${name}: ${cid} left a request in flight`);
    }
  });
}
