/** Backend supervisor and typed protocol client (#5).
 *
 *  Deliberately vscode-free: the extension wires in configuration and logging,
 *  tests wire in a temp dir and the real python. One backend per extension
 *  host; crash settles every pending call and the next request restarts
 *  lazily. All spawns use argument arrays, shell:false, and the deterministic
 *  encoding contract (-X utf8 -B -u + PYTHONUTF8/PYTHONIOENCODING/
 *  PYTHONDONTWRITEBYTECODE), with API-key variables stripped so a child can
 *  never bill outside the user's subscriptions. */

import { spawn, spawnSync, ChildProcess } from "node:child_process";
import * as path from "node:path";
import { LineDecoder } from "./jsonl";
import type {
  AskSettings, BackendEvent, CancelAckEvent, DoneEvent, ReadyEvent, RequestId,
} from "./protocol";
import { PROTOCOL_VERSION } from "./protocol";

/** The epic's guarantee, enforced at the TS boundary too (defense in depth —
 *  serve.py strips these again for its own children). */
export const API_KEY_ENV_VARS = [
  "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN",
  "OPENAI_API_KEY", "OPENAI_ORG_ID", "AZURE_OPENAI_API_KEY",
];

export interface SupervisorConfig {
  backendDir: string;          // where serve.py lives (extension install dir)
  dataRoot: string;            // extension-owned storage, never the workspace
  pythonPath?: string;         // explicit interpreter, empty = auto-detect
  claudePath?: string;
  codexPath?: string;
  fake?: boolean;              // test/dev only; production callers never set it
  log: (line: string) => void; // stderr + lifecycle diagnostics
  handshakeTimeoutMs?: number;
}

export interface PythonResolution {
  ok: boolean;
  argv: string[];       // interpreter plus prefix args (e.g. ["py", "-3"])
  version: string;
  error?: string;
}

const MIN_PYTHON = [3, 10] as const;

export function parsePythonVersion(text: string): [number, number] | undefined {
  const m = /Python\s+(\d+)\.(\d+)/.exec(text);
  return m ? [Number(m[1]), Number(m[2])] : undefined;
}

export function resolvePython(explicit: string | undefined,
                              platform: NodeJS.Platform = process.platform,
                              probe: (argv: string[]) => string | undefined = probePython): PythonResolution {
  const candidates: string[][] = explicit && explicit.trim()
    ? [[explicit.trim()]]
    : platform === "win32"
      ? [["py", "-3"], ["python"], ["python3"]]
      : [["python3"], ["python"]];
  const failures: string[] = [];
  for (const argv of candidates) {
    const output = probe(argv);
    if (output === undefined) {
      failures.push(`${argv.join(" ")}: not runnable`);
      continue;
    }
    const version = parsePythonVersion(output);
    if (!version) {
      failures.push(`${argv.join(" ")}: unrecognized version output`);
      continue;
    }
    const [major, minor] = version;
    if (major > MIN_PYTHON[0] || (major === MIN_PYTHON[0] && minor >= MIN_PYTHON[1])) {
      return { ok: true, argv, version: `${major}.${minor}` };
    }
    failures.push(`${argv.join(" ")}: Python ${major}.${minor} is older than 3.10`);
  }
  return {
    ok: false, argv: [], version: "",
    error: explicit
      ? `configured duet.pythonPath is unusable — ${failures.join("; ")}`
      : `no usable Python 3.10+ found — ${failures.join("; ")}`,
  };
}

function probePython(argv: string[]): string | undefined {
  try {
    const head = argv[0];
    if (!head) return undefined;
    const proc = spawnSync(head, [...argv.slice(1), "--version"],
                           { encoding: "utf-8", timeout: 10_000, shell: false });
    if (proc.error || proc.status !== 0) return undefined;
    return (proc.stdout || proc.stderr || "").trim();
  } catch {
    return undefined;
  }
}

export function backendEnv(base: NodeJS.ProcessEnv = process.env): NodeJS.ProcessEnv {
  const env: NodeJS.ProcessEnv = {};
  for (const [key, value] of Object.entries(base)) {
    if (API_KEY_ENV_VARS.includes(key)) continue;
    env[key] = value;
  }
  // Deterministic encoding regardless of locale, and no bytecode written into
  // the installed extension tree. PYTHONIOENCODING is set (not just UTF8 mode)
  // because an inherited override would outrank -X utf8 for the std streams.
  env.PYTHONUTF8 = "1";
  env.PYTHONIOENCODING = "utf-8";
  env.PYTHONDONTWRITEBYTECODE = "1";
  return env;
}

export function backendArgv(python: string[], config: SupervisorConfig): string[] {
  const argv = [...python, "-X", "utf8", "-B", "-u",
                path.join(config.backendDir, "serve.py"),
                "--data-root", config.dataRoot];
  if (config.claudePath) argv.push("--claude-bin", config.claudePath);
  if (config.codexPath) argv.push("--codex-bin", config.codexPath);
  if (config.fake) argv.push("--fake");
  return argv;
}

type EventListener = (event: BackendEvent) => void;

interface PendingRequest {
  resolve: (event: BackendEvent) => void;
  reject: (error: Error) => void;
  terminal: (event: BackendEvent) => boolean;
  onEvent?: EventListener;
}

export type SupervisorState = "stopped" | "starting" | "ready" | "crashed";

export class Supervisor {
  private child: ChildProcess | undefined;
  private decoder: LineDecoder | undefined;
  private pending = new Map<RequestId, PendingRequest>();
  private conversationListeners = new Map<string, EventListener>();
  private nextId = 1;
  private startPromise: Promise<ReadyEvent> | undefined;
  state: SupervisorState = "stopped";
  ready: ReadyEvent | undefined;

  constructor(private readonly config: SupervisorConfig) {}

  /** Start (or reuse) the backend and return its handshake. */
  start(): Promise<ReadyEvent> {
    if (this.startPromise && this.state !== "crashed" && this.state !== "stopped") {
      return this.startPromise;
    }
    this.startPromise = this.spawnBackend();
    return this.startPromise;
  }

  private spawnBackend(): Promise<ReadyEvent> {
    const python = resolvePython(this.config.pythonPath);
    if (!python.ok) {
      this.state = "crashed";
      return Promise.reject(new Error(python.error));
    }
    this.state = "starting";
    const argv = backendArgv(python.argv, this.config);
    this.config.log(`starting backend: ${argv.join(" ")}`);
    const head = argv[0] as string;
    const child = spawn(head, argv.slice(1), {
      cwd: this.config.backendDir,
      env: backendEnv(),
      shell: false,
      stdio: ["pipe", "pipe", "pipe"],
    });
    this.child = child;
    this.decoder = new LineDecoder({
      onMessage: (message) => this.route(message as BackendEvent),
      onMalformed: (line) => this.config.log(`malformed backend line: ${line.slice(0, 200)}`),
    });
    child.stdout?.on("data", (chunk: Buffer) => this.decoder?.push(chunk));
    child.stderr?.on("data", (chunk: Buffer) =>
      this.config.log(chunk.toString("utf-8").trimEnd()));
    child.on("exit", (code, signal) => this.onExit(code, signal));
    child.on("error", (error) => {
      this.config.log(`backend spawn error: ${error.message}`);
      this.onExit(null, null, error.message);
    });

    return new Promise<ReadyEvent>((resolve, reject) => {
      const timeout = setTimeout(() => {
        reject(new Error("backend did not complete its handshake in time"));
        this.stop();
      }, this.config.handshakeTimeoutMs ?? 20_000);
      this.onceReady = (ready) => {
        clearTimeout(timeout);
        if (ready.protocolVersion !== PROTOCOL_VERSION) {
          reject(new Error(
            `backend speaks protocol v${ready.protocolVersion}; this extension needs v${PROTOCOL_VERSION}`));
          this.stop();
          return;
        }
        this.state = "ready";
        this.ready = ready;
        resolve(ready);
      };
    });
  }

  private onceReady: ((ready: ReadyEvent) => void) | undefined;

  private route(event: BackendEvent): void {
    if (event.event === "ready" && this.onceReady && event.id === undefined) {
      const handler = this.onceReady;
      this.onceReady = undefined;
      handler(event as unknown as ReadyEvent);
      return;
    }
    const cid = typeof event.conversationId === "string" ? event.conversationId : undefined;
    if (cid) this.conversationListeners.get(cid)?.(event);
    const id = event.id as RequestId | undefined;
    if (id !== undefined) {
      const pending = this.pending.get(id);
      if (pending) {
        pending.onEvent?.(event);
        if (pending.terminal(event)) {
          this.pending.delete(id);
          pending.resolve(event);
        }
      }
    }
  }

  private onExit(code: number | null, signal: NodeJS.Signals | null, detail?: string): void {
    const why = detail ?? `exit code ${code}${signal ? `, signal ${signal}` : ""}`;
    if (this.state !== "stopped") {
      this.state = "crashed";
      this.config.log(`backend stopped: ${why}`);
    }
    this.decoder?.end();
    this.child = undefined;
    this.startPromise = undefined;
    const error = new Error(`backend stopped (${why})`);
    for (const [, pending] of this.pending) pending.reject(error);
    this.pending.clear();
    for (const [cid, listener] of this.conversationListeners) {
      listener({ event: "__backend_crashed__", conversationId: cid, detail: why });
    }
  }

  /** Route all events for one conversation (deltas, stages, warnings…). */
  onConversation(conversationId: string, listener: EventListener): () => void {
    this.conversationListeners.set(conversationId, listener);
    return () => {
      if (this.conversationListeners.get(conversationId) === listener) {
        this.conversationListeners.delete(conversationId);
      }
    };
  }

  private send(message: Record<string, unknown>): void {
    if (!this.child?.stdin?.writable) throw new Error("backend is not running");
    this.child.stdin.write(JSON.stringify(message) + "\n");
  }

  private async request(message: Record<string, unknown>,
                        terminal: (event: BackendEvent) => boolean,
                        onEvent?: EventListener): Promise<BackendEvent> {
    await this.start();
    const id: RequestId = `r${this.nextId++}`;
    const promise = new Promise<BackendEvent>((resolve, reject) => {
      this.pending.set(id, { resolve, reject, terminal, onEvent });
    });
    this.send({ ...message, id });
    return promise;
  }

  ask(conversationId: string, question: string, settings: AskSettings,
      onEvent?: EventListener): { done: Promise<DoneEvent>; requestId: RequestId } {
    const id: RequestId = `r${this.nextId++}`;
    const done = (async () => {
      await this.start();
      const promise = new Promise<BackendEvent>((resolve, reject) => {
        this.pending.set(id, {
          resolve, reject,
          terminal: (e) => e.event === "done",
          onEvent,
        });
      });
      this.send({ id, cmd: "ask", conversationId, question, settings });
      return promise as Promise<DoneEvent>;
    })();
    return { done, requestId: id };
  }

  async cancel(conversationId: string, target: RequestId): Promise<CancelAckEvent> {
    return this.request(
      { cmd: "cancel", conversationId, target },
      (e) => e.event === "cancelAck",
    ) as Promise<CancelAckEvent>;
  }

  async attach(conversationId: string): Promise<BackendEvent> {
    return this.request({ cmd: "attach", conversationId }, (e) => e.event === "attached");
  }

  async reset(conversationId: string): Promise<BackendEvent> {
    return this.request({ cmd: "reset", conversationId }, (e) => e.event === "reset");
  }

  async forget(conversationId: string): Promise<BackendEvent> {
    return this.request({ cmd: "forget", conversationId }, (e) => e.event === "forgotten");
  }

  async sessions(): Promise<BackendEvent> {
    return this.request({ cmd: "sessions" }, (e) => e.event === "sessions");
  }

  async probe(): Promise<ReadyEvent> {
    const event = await this.request({ cmd: "probe" }, (e) => e.event === "ready");
    return event as unknown as ReadyEvent;
  }

  stop(): void {
    this.state = "stopped";
    const child = this.child;
    this.child = undefined;
    this.startPromise = undefined;
    if (child) {
      try {
        child.stdin?.end();
      } catch { /* already gone */ }
      const killer = setTimeout(() => {
        try { child.kill("SIGKILL"); } catch { /* already gone */ }
      }, 3000);
      child.once("exit", () => clearTimeout(killer));
      try { child.kill(); } catch { /* already gone */ }
    }
  }
}
