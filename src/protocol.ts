/** Protocol v1 (draft) types — mirror of docs/protocol-v1.md.
 *  Unknown fields must be tolerated everywhere: the contract promises
 *  forward-compatible readers. */

export type AskStatus = "complete" | "cancelled" | "failed";

export interface ReadyEvent {
  event: "ready";
  protocolVersion: number;
  protocolStatus: string;
  backendVersion: string;
  capabilities: string[];
  fake: boolean;
  providers: {
    claude: ProviderInfo & { isolationMissing?: string[] };
    codex: ProviderInfo;
  };
  cwd: string;
  dataRoot: string;
  sessionsDir: string;
  syncWarning: string;
  id?: RequestId;
}

export interface ProviderInfo {
  path: string;
  version: string;
  auth: { supported: boolean; loggedIn?: boolean; method?: string };
}

export type RequestId = string | number;

export interface BackendEvent {
  event: string;
  id?: RequestId;
  conversationId?: string;
  [key: string]: unknown;
}

export interface DoneEvent extends BackendEvent {
  event: "done";
  status: AskStatus;
  reason?: string;
  code?: string;
  calls: number;
  cost: number;
  seconds: number;
}

export interface DeltaEvent extends BackendEvent {
  event: "delta";
  speaker: string;
  text: string;
}

export interface MessageEvent extends BackendEvent {
  event: "message";
  speaker: string;
  stage: string;
  text: string;
  narration?: string[];
  full?: string;
  cost?: number | null;
  model?: string;
  tokens?: Record<string, unknown> | null;
}

export interface StageEvent extends BackendEvent {
  event: "stage";
  stage: string;
  status: string;
  speaker?: string;
}

export interface CancelAckEvent extends BackendEvent {
  event: "cancelAck";
  target: RequestId | null;
  result: "signalled" | "alreadyTerminal" | "notFound";
}

export interface StoredExchange {
  generation: number;
  question: string;
  replies: [string, string][];
  status: AskStatus;
  reason?: string;
  at: string;
}

export interface AttachedEvent extends BackendEvent {
  event: "attached";
  restored: boolean;
  generation: number;
  title: string;
  exchanges: StoredExchange[];
  inContext: number;
  loadError?: string;
}

export interface AskSettings {
  mode?: "parallel" | "dialogue";
  profile?: "software" | "general";
  personas?: boolean;
  rounds?: number;
  turns?: number;
  first?: "fable" | "sol";
  synthesizer?: "claude" | "codex" | "none";
  schema?: boolean;
  repo?: string;
  context?: string[];
  claudeModel?: string;
  claudeEffort?: string;
  codexModel?: string;
  codexEffort?: string;
  timeout?: number;
}

export const PROTOCOL_VERSION = 1;
