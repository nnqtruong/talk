/** Conversation panels (#6, #8): webview lifecycle, streaming, persistence.
 *
 *  The webview is intent-and-render only: it sends {send|stop|reset|forget|
 *  ready} and applies ops the host's reducer produced. Backend access, paths,
 *  settings, and history all stay in the extension host; nothing the webview
 *  says can select a file path or executable. */

import * as crypto from "node:crypto";
import * as vscode from "vscode";
import { DeltaBatcher } from "./batch";
import { acquireLock, refreshLock, releaseLock } from "./lock";
import { renderMarkdown } from "./markdown";
import type { AskSettings, BackendEvent, RequestId } from "./protocol";
import {
  backendCrashed, beginAsk, beginStop, initialState, reduce, ViewState,
} from "./reducer";
import { Supervisor } from "./supervisor";

export const VIEW_TYPE = "duet.conversation";

interface PanelEntry {
  panel: vscode.WebviewPanel;
  state: ViewState;
  batcher: DeltaBatcher;
  unroute: () => void;
  lockHeld: boolean;
  lockTimer?: ReturnType<typeof setInterval>;
  webviewReady: boolean;
  queuedOps: unknown[];
}

export class DuetPanels implements vscode.WebviewPanelSerializer {
  private panels = new Map<string, PanelEntry>();

  constructor(
    private readonly context: vscode.ExtensionContext,
    private readonly supervisor: Supervisor,
    private readonly log: (line: string) => void,
  ) {}

  open(conversationId?: string): void {
    const cid = conversationId ?? crypto.randomUUID();
    const existing = this.panels.get(cid);
    if (existing) {
      existing.panel.reveal();
      return;
    }
    const panel = vscode.window.createWebviewPanel(
      VIEW_TYPE, "Duet", vscode.ViewColumn.Active,
      { enableScripts: true, retainContextWhenHidden: true },
    );
    this.wire(panel, cid);
  }

  async deserializeWebviewPanel(panel: vscode.WebviewPanel, state: unknown): Promise<void> {
    const cid = (state && typeof state === "object" && typeof (state as { cid?: unknown }).cid === "string")
      ? (state as { cid: string }).cid
      : crypto.randomUUID();
    this.wire(panel, cid);
  }

  private wire(panel: vscode.WebviewPanel, cid: string): void {
    panel.webview.options = {
      enableScripts: true,
      localResourceRoots: [vscode.Uri.joinPath(this.context.extensionUri, "media")],
    };
    panel.webview.html = this.html(panel.webview, cid);

    const entry: PanelEntry = {
      panel,
      state: initialState(cid),
      batcher: new DeltaBatcher((delta) => this.post(entry, [{
        op: "delta", requestId: delta.requestId, stage: delta.stage,
        speaker: delta.speaker, text: delta.text,
      }])),
      unroute: () => undefined,
      lockHeld: false,
      webviewReady: false,
      queuedOps: [],
    };
    entry.unroute = this.supervisor.onConversation(cid, (event) => this.onBackendEvent(entry, event));
    this.panels.set(cid, entry);

    panel.onDidDispose(() => {
      entry.batcher.dispose();
      entry.unroute();
      this.releaseAskLock(entry);
      this.panels.delete(cid);
      // Closing a panel never deletes its session (#8): the record stays on
      // disk and Restore Conversation finds it again.
    });
    panel.webview.onDidReceiveMessage((message) => this.onWebviewMessage(entry, message));
  }

  // ---- backend -> webview ----

  private onBackendEvent(entry: PanelEntry, event: BackendEvent): void {
    const cid = entry.state.conversationId;
    if (event.event === "__backend_crashed__") {
      entry.batcher.dispose();
      const { state, ops } = backendCrashed(entry.state, String(event.detail ?? "unknown"));
      entry.state = state;
      this.releaseAskLock(entry);
      this.post(entry, ops);
      return;
    }
    if (event.event === "delta") {
      const id = event.id as RequestId | undefined;
      if (id !== undefined && id === entry.state.activeRequest) {
        entry.batcher.add({
          conversationId: cid, requestId: id,
          stage: "", speaker: String(event.speaker ?? ""),
          text: String(event.text ?? ""),
        });
      }
      return;
    }
    // Any non-delta event flushes that request's pending text first, so the
    // final tail can neither vanish nor bleed into the next stage.
    const id = event.id as RequestId | undefined;
    if (id !== undefined) entry.batcher.flushRequest(cid, id);
    const { state, ops } = reduce(entry.state, event, renderMarkdown);
    entry.state = state;
    if (event.event === "done") this.releaseAskLock(entry);
    this.post(entry, ops);
  }

  private post(entry: PanelEntry, ops: unknown[]): void {
    if (!ops.length) return;
    if (!entry.webviewReady) {
      entry.queuedOps.push(...ops);
      return;
    }
    void entry.panel.webview.postMessage({ type: "ops", ops });
  }

  // ---- webview -> host ----

  private async onWebviewMessage(entry: PanelEntry, message: unknown): Promise<void> {
    if (!message || typeof message !== "object") return;
    const kind = (message as { type?: unknown }).type;
    switch (kind) {
      case "ready": {
        entry.webviewReady = true;
        const queued = entry.queuedOps.splice(0);
        if (queued.length) void entry.panel.webview.postMessage({ type: "ops", ops: queued });
        await this.attach(entry);
        return;
      }
      case "send": {
        const text = String((message as { text?: unknown }).text ?? "").trim();
        if (text) await this.ask(entry, text);
        return;
      }
      case "stop":
        await this.stop(entry);
        return;
      case "reset":
        await this.reset(entry);
        return;
      case "forget":
        await this.forget(entry);
        return;
      default:
        this.log(`ignored unknown webview message: ${String(kind).slice(0, 40)}`);
    }
  }

  private async attach(entry: PanelEntry): Promise<void> {
    try {
      const attached = await this.supervisor.attach(entry.state.conversationId);
      const title = typeof attached.title === "string" && attached.title ? attached.title : "Duet";
      entry.panel.title = title.length > 40 ? `${title.slice(0, 40)}…` : title;
    } catch (error) {
      this.post(entry, [{ op: "note", kind: "error", text: `cannot reach the backend: ${(error as Error).message}` }]);
    }
  }

  private askSettings(): AskSettings {
    const config = vscode.workspace.getConfiguration("duet");
    const folder = vscode.workspace.workspaceFolders?.[0];
    const settings: AskSettings = {
      mode: config.get("mode", "parallel") as AskSettings["mode"],
      profile: config.get("profile", "software") as AskSettings["profile"],
      personas: config.get("personas", true),
      rounds: config.get("rounds", 1),
      turns: config.get("turns", 6),
      first: config.get("first", "fable") as AskSettings["first"],
      synthesizer: config.get("synthesizer", "none") as AskSettings["synthesizer"],
      claudeModel: config.get("claudeModel", ""),
      claudeEffort: config.get("claudeEffort", ""),
      codexModel: config.get("codexModel", ""),
      codexEffort: config.get("codexEffort", ""),
      timeout: config.get("timeout", 900),
    };
    if (folder && settings.profile === "software") settings.repo = folder.uri.fsPath;
    return settings;
  }

  private async ask(entry: PanelEntry, question: string): Promise<void> {
    if (!vscode.workspace.isTrusted) {
      this.post(entry, [{ op: "note", kind: "warn", text: "this workspace is not trusted; Duet will not start model runs here" }]);
      return;
    }
    if (entry.state.activeRequest !== null) {
      this.post(entry, [{ op: "note", kind: "warn", text: "a run is already in flight in this tab — stop it first" }]);
      return;
    }
    if (entry.state.readOnlyReason) {
      this.post(entry, [{ op: "note", kind: "warn", text: `read-only: ${entry.state.readOnlyReason}` }]);
      return;
    }
    if (!(await this.ensureDisclosure())) return;

    const settings = this.askSettings();
    if (settings.profile === "software" && !settings.repo) {
      this.post(entry, [{ op: "note", kind: "warn", text: "the software profile needs an open folder — open one, or set duet.profile to general" }]);
      return;
    }

    const cid = entry.state.conversationId;
    const dataRoot = this.context.globalStorageUri.fsPath;
    const lock = acquireLock(dataRoot, cid);
    if (!lock.acquired) {
      this.post(entry, [{ op: "note", kind: "warn", text: lock.reason ?? "conversation is locked by another window" }]);
      return;
    }
    entry.lockHeld = true;
    entry.lockTimer = setInterval(() => refreshLock(dataRoot, cid), 60_000);

    const { done, requestId } = this.supervisor.ask(cid, question, settings);
    const begun = beginAsk(entry.state, requestId, question);
    entry.state = begun.state;
    this.post(entry, begun.ops);
    try {
      await done;
    } catch (error) {
      // Crash path also arrives via __backend_crashed__; this catch only makes
      // sure the promise rejection never goes unobserved.
      this.log(`ask ${String(requestId)} failed: ${(error as Error).message}`);
    } finally {
      this.releaseAskLock(entry);
    }
  }

  private releaseAskLock(entry: PanelEntry): void {
    if (entry.lockTimer) {
      clearInterval(entry.lockTimer);
      entry.lockTimer = undefined;
    }
    if (entry.lockHeld) {
      releaseLock(this.context.globalStorageUri.fsPath, entry.state.conversationId);
      entry.lockHeld = false;
    }
  }

  private async stop(entry: PanelEntry): Promise<void> {
    const target = entry.state.activeRequest;
    if (target === null) return;
    const begun = beginStop(entry.state);
    entry.state = begun.state;
    this.post(entry, begun.ops);
    try {
      // Stop targets the exact request and conversation; it cannot cancel
      // another panel's run.
      await this.supervisor.cancel(entry.state.conversationId, target);
    } catch (error) {
      this.post(entry, [{ op: "note", kind: "error", text: `stop failed: ${(error as Error).message}` }]);
    }
  }

  private async reset(entry: PanelEntry): Promise<void> {
    try {
      await this.supervisor.reset(entry.state.conversationId);
      await this.attach(entry);
    } catch (error) {
      this.post(entry, [{ op: "note", kind: "error", text: `reset failed: ${(error as Error).message}` }]);
    }
  }

  private async forget(entry: PanelEntry): Promise<void> {
    const choice = await vscode.window.showWarningMessage(
      "Delete this conversation permanently? Its stored history cannot be recovered.",
      { modal: true }, "Delete",
    );
    if (choice !== "Delete") return;
    try {
      await this.supervisor.forget(entry.state.conversationId);
      entry.panel.dispose();
    } catch (error) {
      this.post(entry, [{ op: "note", kind: "error", text: `delete failed: ${(error as Error).message}` }]);
    }
  }

  private async ensureDisclosure(): Promise<boolean> {
    const key = "duet.disclosureAccepted";
    if (this.context.globalState.get<boolean>(key)) return true;
    const choice = await vscode.window.showInformationMessage(
      "Duet sends your question, selected repository/context content, and up to the last 3 completed exchanges of this conversation to BOTH model providers (Anthropic via Claude Code, OpenAI via Codex) through their local CLIs, on your existing subscriptions — no API keys. During critique, each provider's output is relayed to the other. Replies are stored unredacted in this extension's local storage until you delete them.",
      { modal: true }, "I understand — continue",
    );
    if (choice !== "I understand — continue") return false;
    await this.context.globalState.update(key, true);
    return true;
  }

  dispose(): void {
    for (const [, entry] of this.panels) {
      entry.batcher.dispose();
      entry.unroute();
      this.releaseAskLock(entry);
    }
    this.panels.clear();
  }

  // ---- html ----

  private html(webview: vscode.Webview, cid: string): string {
    const nonce = crypto.randomBytes(16).toString("base64");
    const css = webview.asWebviewUri(vscode.Uri.joinPath(this.context.extensionUri, "media", "main.css"));
    const js = webview.asWebviewUri(vscode.Uri.joinPath(this.context.extensionUri, "media", "main.js"));
    // CSP: no remote anything; styles and the one script come from the
    // packaged media/ root, the script nonce-pinned. Model output is rendered
    // by the host's sanitizer before it ever reaches this document.
    return `<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src ${webview.cspSource}; script-src 'nonce-${nonce}'; img-src ${webview.cspSource}; font-src ${webview.cspSource};">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<link rel="stylesheet" href="${css}">
<title>Duet</title>
</head>
<body data-cid="${cid}">
<main id="log" role="log" aria-label="Conversation" tabindex="0"></main>
<div id="statusline" role="status" aria-live="polite"></div>
<footer>
  <textarea id="composer" rows="3" placeholder="Ask Fable and Sol… (Enter sends, Shift+Enter for a new line)" aria-label="Question for both speakers"></textarea>
  <div class="buttons">
    <button id="send" type="button">Send</button>
    <button id="stop" type="button" disabled>Stop</button>
    <button id="reset" type="button" title="Keep history visible but start a fresh context">Reset context</button>
    <button id="forget" type="button" title="Delete this conversation permanently">Delete</button>
  </div>
</footer>
<script nonce="${nonce}" src="${js}"></script>
</body>
</html>`;
  }
}
