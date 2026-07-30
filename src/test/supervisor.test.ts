/** Supervisor tests (#5): resolution and spawn-contract units, plus a live
 *  end-to-end pass over the real fake backend. Requires a Python 3.10+ on
 *  PATH (CI provides one); zero provider calls. */

import { test } from "node:test";
import * as assert from "node:assert/strict";
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import {
  API_KEY_ENV_VARS, backendArgv, backendEnv, parsePythonVersion, resolvePython,
  Supervisor, SupervisorConfig,
} from "../supervisor";
import type { DoneEvent } from "../protocol";

// Compiled location is <repo>/out-test/test/, so the repo root is two up.
const ROOT = path.join(__dirname, "..", "..");

test("python version parsing", () => {
  assert.deepEqual(parsePythonVersion("Python 3.12.4"), [3, 12]);
  assert.deepEqual(parsePythonVersion("Python 3.9.1"), [3, 9]);
  assert.equal(parsePythonVersion("not python"), undefined);
});

test("resolvePython walks candidates and enforces 3.10+", () => {
  const seen: string[] = [];
  const result = resolvePython(undefined, "linux", (argv) => {
    seen.push(argv.join(" "));
    return argv[0] === "python3" ? "Python 3.9.7" : "Python 3.11.2";
  });
  assert.ok(result.ok);
  assert.deepEqual(result.argv, ["python"]);
  assert.deepEqual(seen, ["python3", "python"]);
});

test("resolvePython windows candidates start with the launcher", () => {
  const result = resolvePython(undefined, "win32", (argv) =>
    argv.join(" ") === "py -3" ? "Python 3.10.0" : undefined);
  assert.ok(result.ok);
  assert.deepEqual(result.argv, ["py", "-3"]);
});

test("explicit interpreter that is too old fails with a named reason", () => {
  const result = resolvePython("/opt/py39", "linux", () => "Python 3.9.0");
  assert.ok(!result.ok);
  assert.match(result.error ?? "", /3\.9 is older than 3\.10/);
  assert.match(result.error ?? "", /duet\.pythonPath/);
});

test("backendEnv strips API keys and pins the encoding contract", () => {
  const base: NodeJS.ProcessEnv = {
    PATH: "/usr/bin",
    ANTHROPIC_API_KEY: "sk-leak",
    OPENAI_API_KEY: "sk-leak2",
    PYTHONIOENCODING: "cp1252", // hostile inherited override
  };
  const env = backendEnv(base);
  for (const key of API_KEY_ENV_VARS) assert.ok(!(key in env), `${key} must not leak`);
  assert.equal(env.PYTHONUTF8, "1");
  assert.equal(env.PYTHONIOENCODING, "utf-8", "hostile override must be replaced");
  assert.equal(env.PYTHONDONTWRITEBYTECODE, "1");
  assert.equal(env.PATH, "/usr/bin");
});

test("backendArgv places deterministic flags before serve.py", () => {
  const argv = backendArgv(["py", "-3"], {
    backendDir: "/ext", dataRoot: "/data", claudePath: "/c", codexPath: "",
    fake: true, log: () => undefined,
  });
  assert.deepEqual(argv.slice(0, 6), ["py", "-3", "-X", "utf8", "-B", "-u"]);
  assert.ok(argv.includes("--data-root"));
  assert.ok(argv.includes("--claude-bin"));
  assert.ok(!argv.includes("--codex-bin"));
  assert.ok(argv.includes("--fake"));
});

function liveConfig(tmp: string, log: string[] = []): SupervisorConfig {
  return {
    backendDir: ROOT,
    dataRoot: tmp,
    fake: true,
    log: (line) => log.push(line),
    handshakeTimeoutMs: 30_000,
  };
}

test("live: handshake, fake ask, session attach, clean stop", async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "duet-sup-"));
  const supervisor = new Supervisor(liveConfig(tmp));
  // Developer machines may carry stale bytecode from TUI runs; the contract is
  // that *this launch* writes none, so snapshot what exists beforehand.
  const pycache = path.join(ROOT, "__pycache__");
  const preexisting = new Set(fs.existsSync(pycache) ? fs.readdirSync(pycache) : []);
  try {
    const ready = await supervisor.start();
    assert.equal(ready.protocolVersion, 1);
    assert.equal(ready.fake, true);

    const events: string[] = [];
    const off = supervisor.onConversation("t", (e) => events.push(e.event));
    const { done } = supervisor.ask("t", "live smoke — trả lời 👋", { profile: "general", rounds: 0 });
    const result = (await done) as DoneEvent;
    assert.equal(result.status, "complete");
    assert.ok(events.includes("delta"), "deltas were routed to the conversation");
    off();

    const attached = await supervisor.attach("t");
    assert.equal(attached.restored, true);

    // No bytecode beside the packaged source (#5): -B held.
    const now = fs.existsSync(pycache) ? fs.readdirSync(pycache) : [];
    const fresh = now.filter((name) => !preexisting.has(name));
    assert.deepEqual(fresh, [],
      "backend launch must not write __pycache__ into the install tree");
  } finally {
    supervisor.stop();
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});

test("live: crash settles pending work and a later start recovers", async () => {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), "duet-sup-"));
  const log: string[] = [];
  const supervisor = new Supervisor(liveConfig(tmp, log));
  try {
    await supervisor.start();
    const crashes: string[] = [];
    supervisor.onConversation("t", (e) => {
      if (e.event === "__backend_crashed__") crashes.push(String(e.detail));
    });
    const { done } = supervisor.ask("t", "[[slow:Fable]] hang", {
      profile: "general", mode: "dialogue", turns: 1, first: "fable",
    });
    // Kill the child out from under the supervisor.
    (supervisor as unknown as { child?: { kill: (s: string) => void } }).child?.kill("SIGKILL");
    await assert.rejects(done, /backend stopped/);
    assert.equal(crashes.length, 1);
    assert.equal(supervisor.state, "crashed");

    const ready = await supervisor.start(); // lazy restart works
    assert.equal(ready.protocolVersion, 1);
  } finally {
    supervisor.stop();
    fs.rmSync(tmp, { recursive: true, force: true });
  }
});
