/** Conversation view state machine (#6).
 *
 *  Pure: (state, event) -> {state, ops}. The webview applies ops verbatim and
 *  holds no logic of its own; every protocol quirk — duplicate terminals,
 *  stale-request events, out-of-order arrivals after a crash — is decided
 *  here, where node:test can reach it. */

import type { AskStatus, BackendEvent, StoredExchange } from "./protocol";

export type RunPhase = "idle" | "queued" | "running" | "stopping";

export interface ViewState {
  conversationId: string;
  activeRequest: string | number | null;
  phase: RunPhase;
  queuePosition: number;
  generation: number;
  title: string;
  readOnlyReason: string;
  seenTerminals: (string | number)[];
}

export type Op =
  | { op: "note"; kind: "info" | "warn" | "error"; text: string }
  | { op: "stage"; requestId: string | number; stage: string; status: string }
  | { op: "question"; requestId: string | number; text: string }
  | { op: "delta"; requestId: string | number; stage: string; speaker: string; text: string }
  | { op: "message"; requestId: string | number; stage: string; speaker: string;
      html: string; narration: string[]; meta: string }
  | { op: "speakerError"; requestId: string | number; speaker: string; text: string }
  | { op: "terminal"; requestId: string | number; status: AskStatus; detail: string }
  | { op: "status"; phase: RunPhase; text: string }
  | { op: "history"; exchanges: StoredExchange[]; inContext: number; generation: number }
  | { op: "resetBoundary"; generation: number };

export interface Reduction {
  state: ViewState;
  ops: Op[];
}

export function initialState(conversationId: string): ViewState {
  return {
    conversationId,
    activeRequest: null,
    phase: "idle",
    queuePosition: 0,
    generation: 0,
    title: "",
    readOnlyReason: "",
    seenTerminals: [],
  };
}

function meta(event: BackendEvent): string {
  const bits: string[] = [];
  if (typeof event.model === "string" && event.model && event.model !== "fake") bits.push(event.model);
  if (typeof event.cost === "number" && event.cost) bits.push(`$${event.cost.toFixed(4)}`);
  const tokens = event.tokens as Record<string, unknown> | null | undefined;
  if (tokens && typeof tokens.output_tokens === "number") bits.push(`${tokens.output_tokens} out tok`);
  return bits.join(" · ");
}

export function reduce(
  state: ViewState,
  event: BackendEvent,
  renderMarkdown: (text: string) => string,
): Reduction {
  const ops: Op[] = [];
  const next: ViewState = { ...state, seenTerminals: [...state.seenTerminals] };
  const id = event.id as string | number | undefined;

  // Events for another conversation are routed away before the reducer, but a
  // stale request id can still arrive after crash/restart. Everything that
  // mutates the transcript checks it belongs to the active request or is a
  // fresh terminal.
  const isActive = id !== undefined && id === state.activeRequest;

  switch (event.event) {
    case "queued":
      if (isActive) {
        next.phase = "queued";
        next.queuePosition = Number(event.position) || 0;
        ops.push({ op: "status", phase: "queued", text: `queued · position ${next.queuePosition}` });
      }
      break;

    case "start":
      if (isActive) {
        next.phase = "running";
        next.queuePosition = 0;
        ops.push({ op: "status", phase: "running", text: String(event.plan ?? "working") });
      }
      break;

    case "stage":
      if (isActive) {
        ops.push({ op: "stage", requestId: id, stage: String(event.stage ?? ""), status: String(event.status ?? "") });
      }
      break;

    case "delta":
      if (isActive) {
        ops.push({
          op: "delta", requestId: id,
          stage: String(event.stage ?? ""), speaker: String(event.speaker ?? ""),
          text: String(event.text ?? ""),
        });
      }
      break;

    case "message":
      if (isActive) {
        ops.push({
          op: "message", requestId: id,
          stage: String(event.stage ?? ""), speaker: String(event.speaker ?? ""),
          html: renderMarkdown(String(event.text ?? "")),
          narration: Array.isArray(event.narration) ? (event.narration as string[]) : [],
          meta: meta(event),
        });
      }
      break;

    case "error":
      if (isActive) {
        if (typeof event.speaker === "string" && event.speaker) {
          ops.push({ op: "speakerError", requestId: id, speaker: event.speaker, text: String(event.message ?? "") });
        } else {
          ops.push({ op: "note", kind: "error", text: String(event.message ?? "backend error") });
        }
      }
      break;

    case "done": {
      if (id === undefined) break;
      if (next.seenTerminals.includes(id)) break; // duplicate terminal: ignore
      next.seenTerminals.push(id);
      if (next.seenTerminals.length > 100) next.seenTerminals.shift();
      const status = (event.status as AskStatus) ?? "failed";
      const detailBits: string[] = [];
      if (typeof event.reason === "string" && event.reason) detailBits.push(event.reason);
      if (typeof event.seconds === "number") detailBits.push(`${event.seconds}s`);
      if (typeof event.cost === "number" && event.cost) detailBits.push(`$${event.cost.toFixed(4)}`);
      ops.push({ op: "terminal", requestId: id, status, detail: detailBits.join(" · ") });
      if (id === state.activeRequest) {
        next.activeRequest = null;
        next.phase = "idle";
        ops.push({ op: "status", phase: "idle", text: "" });
      }
      break;
    }

    case "warning":
      ops.push({ op: "note", kind: "warn", text: String(event.message ?? "") });
      break;

    case "attached": {
      next.generation = Number(event.generation) || 0;
      next.title = String(event.title ?? "");
      const exchanges = Array.isArray(event.exchanges) ? (event.exchanges as StoredExchange[]) : [];
      ops.push({
        op: "history", exchanges,
        inContext: Number(event.inContext) || 0,
        generation: next.generation,
      });
      if (typeof event.loadError === "string" && event.loadError) {
        next.readOnlyReason = event.loadError;
        ops.push({ op: "note", kind: "warn", text: event.loadError });
      }
      break;
    }

    case "reset":
      next.generation = Number(event.generation) || state.generation + 1;
      ops.push({ op: "resetBoundary", generation: next.generation });
      break;

    default:
      break; // forward compatibility: unknown events are ignored
  }
  return { state: next, ops };
}

/** The user pressed Send: claim the request id before any backend event. */
export function beginAsk(state: ViewState, requestId: string | number, question: string): Reduction {
  const next = { ...state, activeRequest: requestId, phase: "running" as RunPhase };
  return {
    state: next,
    ops: [
      { op: "question", requestId, text: question },
      { op: "status", phase: "running", text: "asking both speakers" },
    ],
  };
}

export function beginStop(state: ViewState): Reduction {
  if (state.activeRequest === null) return { state, ops: [] };
  return {
    state: { ...state, phase: "stopping" },
    ops: [{ op: "status", phase: "stopping", text: "stopping…" }],
  };
}

/** Backend crashed: fail the in-flight request visibly, never silently. */
export function backendCrashed(state: ViewState, detail: string): Reduction {
  const ops: Op[] = [{ op: "note", kind: "error", text: `backend stopped: ${detail}` }];
  if (state.activeRequest !== null) {
    ops.push({ op: "terminal", requestId: state.activeRequest, status: "failed", detail: "backend crashed" });
  }
  return { state: { ...state, activeRequest: null, phase: "idle" }, ops };
}
