/** Setup report (#7): pure computation from observed inputs.
 *
 *  Exactly three user-facing states — Checking, Ready, Action required — with
 *  details underneath. "Ready" is defined narrowly: required runtimes and
 *  executables were located and version checks passed. It never claims
 *  provider authentication was proven; a reported login state is an advisory,
 *  and only a real request establishes end-to-end readiness. Nothing here
 *  invents an auth/quota taxonomy from string patterns. */

import type { ReadyEvent } from "./protocol";
import type { PythonResolution } from "./supervisor";

export type ItemState = "ready" | "action" | "info";

export interface SetupItem {
  label: string;
  state: ItemState;
  detail: string;
  remedy?: string;
}

export interface SetupReport {
  overall: "Ready" | "Action required";
  items: SetupItem[];
}

export interface SetupInputs {
  python: PythonResolution;
  handshake?: ReadyEvent;
  handshakeError?: string;
  workspaceTrusted: boolean;
  hasWorkspaceFolder: boolean;
  profile: string;
  lastExercisedNote?: string; // e.g. "fixtures last captured against claude 2.1.72"
}

function authAdvisory(name: string, auth: { supported: boolean; loggedIn?: boolean; method?: string }): SetupItem {
  if (!auth.supported) {
    return {
      label: `${name} login`,
      state: "info",
      detail: "login state could not be checked (unsupported or timed out) — this is advisory, not a failure",
    };
  }
  if (auth.loggedIn === false) {
    return {
      label: `${name} login`,
      state: "action",
      detail: `${name} reports it is not logged in`,
      remedy: name === "Claude Code" ? "run `claude` and use /login" : "run `codex login`",
    };
  }
  return {
    label: `${name} login`,
    state: "info",
    detail: "CLI reports signed in — confirmed only by a successful real run",
  };
}

export function computeSetupReport(inputs: SetupInputs): SetupReport {
  const items: SetupItem[] = [];

  if (inputs.python.ok) {
    items.push({ label: "Python", state: "ready", detail: `Python ${inputs.python.version} (${inputs.python.argv.join(" ")})` });
  } else {
    items.push({
      label: "Python", state: "action",
      detail: inputs.python.error ?? "no usable interpreter",
      remedy: "install Python 3.10+ or set duet.pythonPath",
    });
  }

  if (inputs.handshake) {
    const h = inputs.handshake;
    items.push({
      label: "Backend", state: "ready",
      detail: `backend ${h.backendVersion}, protocol v${h.protocolVersion} (${h.protocolStatus})`,
    });
    const claude = h.providers.claude;
    if (!claude.path) {
      items.push({
        label: "Claude Code", state: "action",
        detail: "claude CLI not found",
        remedy: "install Claude Code, or set duet.claudePath",
      });
    } else if ((claude.isolationMissing ?? []).length > 0) {
      items.push({
        label: "Claude Code", state: "action",
        detail: `${claude.path} (${claude.version || "unknown version"}) lacks required isolation flags: ${(claude.isolationMissing ?? []).join(", ")} — Duet fails closed rather than run without them`,
        remedy: "update Claude Code",
      });
    } else {
      items.push({
        label: "Claude Code", state: "ready",
        detail: `${claude.path} — ${claude.version || "version unknown"}`,
      });
      items.push(authAdvisory("Claude Code", claude.auth));
    }
    const codex = h.providers.codex;
    if (!codex.path) {
      items.push({
        label: "Codex", state: "action",
        detail: "codex CLI not found (checked PATH, ChatGPT.app, VS Code extensions)",
        remedy: "install Codex or set duet.codexPath — e.g. ln -s /Applications/ChatGPT.app/Contents/Resources/codex ~/.local/bin/codex",
      });
    } else {
      items.push({
        label: "Codex", state: "ready",
        detail: `${codex.path} — ${codex.version || "version unknown"}`,
      });
      items.push(authAdvisory("Codex", codex.auth));
    }
    if (h.syncWarning) {
      items.push({ label: "Storage", state: "info", detail: h.syncWarning });
    }
  } else {
    items.push({
      label: "Backend", state: "action",
      detail: inputs.handshakeError ?? "backend did not start",
      remedy: "see the Duet output channel for the backend's stderr",
    });
  }

  if (!inputs.workspaceTrusted) {
    items.push({
      label: "Workspace trust", state: "action",
      detail: "this workspace is not trusted; Duet will not read it or start model runs",
      remedy: "trust the workspace (Manage Workspace Trust) or use the general profile in a trusted window",
    });
  } else if (inputs.profile === "software" && !inputs.hasWorkspaceFolder) {
    items.push({
      label: "Workspace", state: "action",
      detail: "the software profile needs an open folder for the speakers to read",
      remedy: "open a folder, or switch duet.profile to general",
    });
  } else {
    items.push({ label: "Workspace", state: "ready", detail: inputs.profile === "software" ? "folder available for read-only analysis" : "general profile — no repository access" });
  }

  if (inputs.lastExercisedNote) {
    items.push({ label: "Compatibility", state: "info", detail: inputs.lastExercisedNote });
  }

  return {
    overall: items.some((item) => item.state === "action") ? "Action required" : "Ready",
    items,
  };
}
