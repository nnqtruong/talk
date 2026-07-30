/** Same-record multi-window policy (#8): one writer per conversation.
 *
 *  Two VS Code windows mean two extension hosts and two backend processes over
 *  the same session file; atomic replace alone still loses updates. Policy:
 *  an advisory lock file per conversation under the shared data root, taken
 *  before an ask, refreshed while held, released on terminal/dispose. A live
 *  lock held elsewhere makes this window's tab read-only for asking, with the
 *  holder surfaced — never a silent overwrite. */

import * as fs from "node:fs";
import * as path from "node:path";

const STALE_MS = 10 * 60 * 1000;

export interface LockResult {
  acquired: boolean;
  holderPid?: number;
  reason?: string;
}

function lockPath(dataRoot: string, conversationId: string): string {
  const safe = conversationId.replace(/[^A-Za-z0-9_-]/g, "").slice(0, 80) || "unnamed";
  return path.join(dataRoot, "locks", `${safe}.lock`);
}

function pidAlive(pid: number): boolean {
  try {
    process.kill(pid, 0);
    return true;
  } catch (error) {
    return (error as NodeJS.ErrnoException).code === "EPERM";
  }
}

export function acquireLock(dataRoot: string, conversationId: string,
                            pid: number = process.pid): LockResult {
  const file = lockPath(dataRoot, conversationId);
  fs.mkdirSync(path.dirname(file), { recursive: true });
  for (let attempt = 0; attempt < 2; attempt++) {
    try {
      const fd = fs.openSync(file, "wx");
      fs.writeSync(fd, JSON.stringify({ pid, at: Date.now() }));
      fs.closeSync(fd);
      return { acquired: true };
    } catch (error) {
      if ((error as NodeJS.ErrnoException).code !== "EEXIST") {
        return { acquired: false, reason: `cannot create lock: ${(error as Error).message}` };
      }
      let holder: { pid?: number; at?: number } = {};
      try {
        holder = JSON.parse(fs.readFileSync(file, "utf-8"));
      } catch { /* unreadable lock counts as stale */ }
      const stale = !holder.at || Date.now() - holder.at > STALE_MS
        || !holder.pid || holder.pid === pid || !pidAlive(holder.pid);
      if (stale) {
        try { fs.unlinkSync(file); } catch { /* raced; retry once */ }
        continue;
      }
      return {
        acquired: false, holderPid: holder.pid,
        reason: `this conversation is being used by another VS Code window (pid ${holder.pid}); it is read-only here until that window releases it`,
      };
    }
  }
  return { acquired: false, reason: "could not acquire the conversation lock" };
}

export function refreshLock(dataRoot: string, conversationId: string,
                            pid: number = process.pid): void {
  const file = lockPath(dataRoot, conversationId);
  try {
    fs.writeFileSync(file, JSON.stringify({ pid, at: Date.now() }));
  } catch { /* refresh is best-effort */ }
}

export function releaseLock(dataRoot: string, conversationId: string,
                            pid: number = process.pid): void {
  const file = lockPath(dataRoot, conversationId);
  try {
    const holder = JSON.parse(fs.readFileSync(file, "utf-8"));
    if (holder.pid === pid) fs.unlinkSync(file);
  } catch { /* nothing to release */ }
}
