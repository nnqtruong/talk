import { test } from "node:test";
import * as assert from "node:assert/strict";
import type { ReadyEvent } from "../protocol";
import { computeSetupReport } from "../setupReport";

const okPython = { ok: true, argv: ["python3"], version: "3.12" };

function handshake(overrides: Partial<ReadyEvent["providers"]["claude"]> = {},
                   codexOverrides: Partial<ReadyEvent["providers"]["codex"]> = {}): ReadyEvent {
  return {
    event: "ready", protocolVersion: 1, protocolStatus: "draft",
    backendVersion: "0.1.0", capabilities: [], fake: false,
    providers: {
      claude: { path: "/bin/claude", version: "2.1.72", isolationMissing: [],
                auth: { supported: true, loggedIn: true, method: "claude.ai" }, ...overrides },
      codex: { path: "/bin/codex", version: "0.146.0",
               auth: { supported: false }, ...codexOverrides },
    },
    cwd: "", dataRoot: "", sessionsDir: "", syncWarning: "",
  };
}

const base = {
  python: okPython,
  workspaceTrusted: true,
  hasWorkspaceFolder: true,
  profile: "software",
};

test("everything found: Ready, with auth strictly advisory", () => {
  const report = computeSetupReport({ ...base, handshake: handshake() });
  assert.equal(report.overall, "Ready");
  const auth = report.items.find((i) => i.label === "Claude Code login");
  assert.equal(auth?.state, "info");
  assert.match(auth?.detail ?? "", /confirmed only by a successful real run/);
});

test("missing python is Action required with a remedy", () => {
  const report = computeSetupReport({
    ...base,
    python: { ok: false, argv: [], version: "", error: "no usable Python 3.10+ found" },
    handshakeError: "no interpreter",
  });
  assert.equal(report.overall, "Action required");
  const item = report.items.find((i) => i.label === "Python");
  assert.equal(item?.state, "action");
  assert.match(item?.remedy ?? "", /3\.10\+|pythonPath/);
});

test("missing claude and codex each name the failing prerequisite", () => {
  const report = computeSetupReport({
    ...base,
    handshake: handshake({ path: "", version: "" }, { path: "", version: "" }),
  });
  assert.equal(report.overall, "Action required");
  assert.equal(report.items.find((i) => i.label === "Claude Code")?.state, "action");
  assert.equal(report.items.find((i) => i.label === "Codex")?.state, "action");
});

test("isolation-flag gaps fail closed and say so", () => {
  const report = computeSetupReport({
    ...base,
    handshake: handshake({ isolationMissing: ["--strict-mcp-config"] }),
  });
  const item = report.items.find((i) => i.label === "Claude Code");
  assert.equal(item?.state, "action");
  assert.match(item?.detail ?? "", /fails closed/);
});

test("explicit logged-out is Action required; unsupported check is only advisory", () => {
  const out = computeSetupReport({
    ...base,
    handshake: handshake({ auth: { supported: true, loggedIn: false } }),
  });
  assert.equal(out.items.find((i) => i.label === "Claude Code login")?.state, "action");
  const unsupported = computeSetupReport({ ...base, handshake: handshake() });
  assert.equal(unsupported.items.find((i) => i.label === "Codex login")?.state, "info");
});

test("untrusted workspace and folderless software profile require action", () => {
  const untrusted = computeSetupReport({ ...base, handshake: handshake(), workspaceTrusted: false });
  assert.equal(untrusted.overall, "Action required");
  const folderless = computeSetupReport({ ...base, handshake: handshake(), hasWorkspaceFolder: false });
  assert.equal(folderless.overall, "Action required");
  const general = computeSetupReport({
    ...base, handshake: handshake(), hasWorkspaceFolder: false, profile: "general",
  });
  assert.equal(general.overall, "Ready", "general profile reaches Ready with no folder");
});
