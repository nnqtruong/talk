import { test } from "node:test";
import * as assert from "node:assert/strict";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { acquireLock, releaseLock } from "../lock";

function tmpRoot(): string {
  return fs.mkdtempSync(path.join(os.tmpdir(), "duet-lock-"));
}

test("acquire, conflict with a live holder, release, reacquire", () => {
  const root = tmpRoot();
  try {
    assert.ok(acquireLock(root, "conv", process.pid).acquired);
    // Same conversation, different (live) pid: our own pid stands in for a
    // live process; use it as the holder and try a "second window" pid path
    // by re-reading with a different caller pid.
    const second = acquireLock(root, "conv", process.pid + 1_000_000);
    // pid+1e6 is the caller; holder is process.pid which is alive -> refused.
    assert.ok(!second.acquired);
    assert.match(second.reason ?? "", /another VS Code window/);
    releaseLock(root, "conv", process.pid);
    assert.ok(acquireLock(root, "conv", process.pid + 1_000_000).acquired);
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
});

test("stale locks (dead pid) are broken", () => {
  const root = tmpRoot();
  try {
    const dir = path.join(root, "locks");
    fs.mkdirSync(dir, { recursive: true });
    fs.writeFileSync(path.join(dir, "conv.lock"),
      JSON.stringify({ pid: 999_999_999, at: Date.now() }));
    assert.ok(acquireLock(root, "conv", process.pid).acquired,
      "a lock held by a dead process must not block forever");
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
});

test("expired locks are broken even if the pid check is inconclusive", () => {
  const root = tmpRoot();
  try {
    const dir = path.join(root, "locks");
    fs.mkdirSync(dir, { recursive: true });
    fs.writeFileSync(path.join(dir, "conv.lock"),
      JSON.stringify({ pid: process.pid, at: Date.now() - 11 * 60 * 1000 }));
    assert.ok(acquireLock(root, "conv", process.pid + 1).acquired);
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
});

test("release only removes a lock this pid owns", () => {
  const root = tmpRoot();
  try {
    assert.ok(acquireLock(root, "conv", process.pid).acquired);
    releaseLock(root, "conv", process.pid + 1); // not the holder
    const still = acquireLock(root, "conv", process.pid + 1);
    assert.ok(!still.acquired, "foreign release must not free the lock");
  } finally {
    fs.rmSync(root, { recursive: true, force: true });
  }
});
