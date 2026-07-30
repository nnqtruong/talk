import { test } from "node:test";
import * as assert from "node:assert/strict";
import { LineDecoder } from "../jsonl";

function collect() {
  const messages: Record<string, unknown>[] = [];
  const malformed: string[] = [];
  const decoder = new LineDecoder({
    onMessage: (m) => messages.push(m),
    onMalformed: (l) => malformed.push(l),
  });
  return { decoder, messages, malformed };
}

test("splits multiple JSON lines in one chunk", () => {
  const { decoder, messages } = collect();
  decoder.push(Buffer.from('{"a":1}\n{"b":2}\n'));
  assert.equal(messages.length, 2);
  assert.equal(messages[1]?.b, 2);
});

test("reassembles a line split across chunks", () => {
  const { decoder, messages } = collect();
  decoder.push(Buffer.from('{"event":"del'));
  decoder.push(Buffer.from('ta","text":"hi"}\n'));
  assert.equal(messages.length, 1);
  assert.equal(messages[0]?.text, "hi");
});

test("handles a UTF-8 character split across chunk boundaries", () => {
  const { decoder, messages } = collect();
  const bytes = Buffer.from('{"text":"Bạn khỏe 👋"}\n', "utf-8");
  // Split in the middle of the multibyte emoji.
  const cut = bytes.length - 5;
  decoder.push(bytes.subarray(0, cut));
  decoder.push(bytes.subarray(cut));
  assert.equal(messages.length, 1);
  assert.equal(messages[0]?.text, "Bạn khỏe 👋");
});

test("malformed lines are reported, not thrown, and the stream continues", () => {
  const { decoder, messages, malformed } = collect();
  decoder.push(Buffer.from('not json at all\n{"ok":true}\n[1,2]\n'));
  assert.equal(messages.length, 1);
  assert.equal(malformed.length, 2);
});

test("end() flushes a trailing unterminated line", () => {
  const { decoder, messages } = collect();
  decoder.push(Buffer.from('{"tail":true}'));
  assert.equal(messages.length, 0);
  decoder.end();
  assert.equal(messages.length, 1);
});
