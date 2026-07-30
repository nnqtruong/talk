/** Extension entry point: activation, commands, trust, supervisor lifecycle. */

import * as vscode from "vscode";
import { DuetPanels, VIEW_TYPE } from "./panel";
import type { ReadyEvent } from "./protocol";
import { computeSetupReport, SetupReport } from "./setupReport";
import { resolvePython, Supervisor } from "./supervisor";

let supervisor: Supervisor | undefined;
let panels: DuetPanels | undefined;

function config<T>(key: string, fallback: T): T {
  return vscode.workspace.getConfiguration("duet").get<T>(key, fallback);
}

export function activate(context: vscode.ExtensionContext): void {
  const output = vscode.window.createOutputChannel("Duet");
  const log = (line: string) => output.appendLine(line);

  // The dev/test-only fake path cannot ship enabled: it requires a
  // non-production extension mode AND the explicit environment variable.
  const fake = context.extensionMode !== vscode.ExtensionMode.Production
    && process.env.DUET_FAKE === "1";

  supervisor = new Supervisor({
    backendDir: context.extensionUri.fsPath,
    dataRoot: context.globalStorageUri.fsPath,
    pythonPath: config("pythonPath", ""),
    claudePath: config("claudePath", ""),
    codexPath: config("codexPath", ""),
    fake,
    log,
  });
  panels = new DuetPanels(context, supervisor, log);

  context.subscriptions.push(
    output,
    vscode.window.registerWebviewPanelSerializer(VIEW_TYPE, panels),

    vscode.commands.registerCommand("duet.openConversation", () => {
      panels?.open();
    }),

    vscode.commands.registerCommand("duet.restoreConversation", async () => {
      if (!supervisor) return;
      try {
        const listing = await supervisor.sessions();
        const rows = Array.isArray(listing.sessions)
          ? (listing.sessions as Array<Record<string, unknown>>) : [];
        if (!rows.length) {
          void vscode.window.showInformationMessage("Duet: no stored conversations yet.");
          return;
        }
        const pick = await vscode.window.showQuickPick(
          rows.map((row) => ({
            label: String(row.title ?? "(untitled)"),
            description: `${row.exchanges ?? 0} exchange(s) · ${String(row.updated ?? "")}`,
            cid: String(row.cid ?? ""),
          })),
          { placeHolder: "Restore a Duet conversation" },
        );
        if (pick?.cid) panels?.open(pick.cid);
      } catch (error) {
        void vscode.window.showErrorMessage(`Duet: ${(error as Error).message}`);
      }
    }),

    vscode.commands.registerCommand("duet.checkSetup", () => runSetupCheck(context, output, fake)),

    // Configuration changes affecting the backend trigger a fresh start on the
    // next request (#7: re-probe without reloading VS Code).
    vscode.workspace.onDidChangeConfiguration((event) => {
      if (event.affectsConfiguration("duet.pythonPath")
        || event.affectsConfiguration("duet.claudePath")
        || event.affectsConfiguration("duet.codexPath")) {
        log("duet executable configuration changed; backend will restart on next use");
        supervisor?.stop();
        supervisor = new Supervisor({
          backendDir: context.extensionUri.fsPath,
          dataRoot: context.globalStorageUri.fsPath,
          pythonPath: config("pythonPath", ""),
          claudePath: config("claudePath", ""),
          codexPath: config("codexPath", ""),
          fake,
          log,
        });
        if (panels) panels.dispose();
        panels = new DuetPanels(context, supervisor, log);
      }
    }),
  );
}

async function runSetupCheck(context: vscode.ExtensionContext,
                             output: vscode.OutputChannel, fake: boolean): Promise<void> {
  await vscode.window.withProgress(
    { location: vscode.ProgressLocation.Notification, title: "Duet: checking setup…" },
    async () => {
      const python = resolvePython(config("pythonPath", "") || undefined);
      let handshake: ReadyEvent | undefined;
      let handshakeError: string | undefined;
      if (python.ok && supervisor) {
        try {
          handshake = supervisor.state === "ready" && supervisor.ready
            ? await supervisor.probe()
            : await supervisor.start();
        } catch (error) {
          handshakeError = (error as Error).message;
        }
      } else if (!python.ok) {
        handshakeError = python.error;
      }
      const report = computeSetupReport({
        python,
        handshake,
        handshakeError,
        workspaceTrusted: vscode.workspace.isTrusted,
        hasWorkspaceFolder: (vscode.workspace.workspaceFolders?.length ?? 0) > 0,
        profile: config("profile", "software"),
        lastExercisedNote: fake ? "running in fake mode — no provider is exercised" : undefined,
      });
      presentReport(report, output);
    },
  );
}

function presentReport(report: SetupReport, output: vscode.OutputChannel): void {
  const icon = { ready: "$(check)", action: "$(warning)", info: "$(info)" } as const;
  output.appendLine("");
  output.appendLine(`Duet setup: ${report.overall}`);
  for (const item of report.items) {
    output.appendLine(`  [${item.state.toUpperCase().padEnd(6)}] ${item.label}: ${item.detail}`);
    if (item.remedy) output.appendLine(`           -> ${item.remedy}`);
  }
  const quickpick = vscode.window.createQuickPick();
  quickpick.title = `Duet setup — ${report.overall}`;
  quickpick.placeholder = "Details are also in the Duet output channel";
  quickpick.items = report.items.map((item) => ({
    label: `${icon[item.state]} ${item.label}`,
    description: item.detail,
    detail: item.remedy ? `→ ${item.remedy}` : undefined,
  }));
  quickpick.onDidHide(() => quickpick.dispose());
  quickpick.show();
  output.show(true);
}

export function deactivate(): void {
  panels?.dispose();
  supervisor?.stop();
}
