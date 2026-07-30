#!/usr/bin/env python3
"""Per-conversation session records, owned by the backend.

Why the backend owns this and not the webview: `context_for` splices recent
exchanges into every prompt, so history is *executable* prompt state, not display
data. If the client were authoritative, a reloaded tab could feed model context
supplied by client state - including exchanges the user believed a reset had
cleared. The webview keeps ids and titles; what enters a prompt comes from here.

Design decisions worth not re-litigating:

* **Write-through, not write-at-end.** The record is rewritten after every
  canonical mutation. Persisting only at the end of a run leaves a crash window
  between mutating state and reaching disk.
* **Atomic replacement.** Unlike a transcript written once at exit with no
  reader, this file is rewritten every turn and read back by a different process,
  so a torn write is precisely the loss mode. Temp file plus `os.replace`.
* **A per-conversation lock, not just atomic replace.** Reset runs in the reader
  thread and completion in the main loop. `os.replace` gives an untorn file and
  still allows a lost update: reset lands, then an in-flight completion flushes
  stale bytes over it. The lock is held across read-modify-write.
* **Reset is a boundary, not a delete.** It advances `generation`; older
  exchanges stay on disk for the transcript and are excluded from prompts. The
  stronger claim - "pre-reset exchanges exist and are absent from the prompt" -
  is also the one that does not throw away paid-for output.
* **Interrupted exchanges are kept and flagged.** Dropping them would make the
  visible record diverge from what the user saw before pressing Stop. They are
  excluded from prompt context: half a discussion someone cancelled should not
  silently become permanent context for that tab.
* **A version int and try/except, not a schema validator.** Only this program
  writes these files; an unreadable one opens the tab display-only.
"""

from __future__ import annotations

import json
import os
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

VERSION = 1
CONTEXT_EXCHANGES = 3  # how many recent exchanges reach a prompt


def sessions_dir() -> Path:
    """Beside the runs directory, so it inherits "not in a synced folder"."""
    import duet

    return duet.default_runs_dir().parent / "sessions"


def _now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def blank(cid: str) -> dict[str, Any]:
    return {
        "version": VERSION,
        "cid": cid,
        "created": _now(),
        "updated": _now(),
        "generation": 0,
        "title": "",
        "exchanges": [],
    }


class SessionStore:
    """One JSON record per conversation id."""

    def __init__(self, directory: Path | None = None) -> None:
        self.dir = Path(directory) if directory else sessions_dir()
        self._locks: dict[str, threading.Lock] = {}
        self._locks_guard = threading.Lock()

    # ---- plumbing ----

    def lock_for(self, cid: str) -> threading.Lock:
        with self._locks_guard:
            lock = self._locks.get(cid)
            if lock is None:
                lock = threading.Lock()
                self._locks[cid] = lock
            return lock

    def path_for(self, cid: str) -> Path:
        safe = "".join(ch for ch in cid if ch.isalnum() or ch in "-_")[:80]
        return self.dir / f"{safe or 'unnamed'}.json"

    def _read(self, cid: str) -> dict[str, Any] | None:
        path = self.path_for(cid)
        if not path.is_file():
            return None
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError, UnicodeDecodeError):
            return None
        if not isinstance(record, dict) or record.get("version") != VERSION:
            return None
        if not isinstance(record.get("exchanges"), list):
            return None
        record.setdefault("generation", 0)
        record.setdefault("title", "")
        record.setdefault("cid", cid)
        return record

    def _write(self, record: dict[str, Any]) -> None:
        self.dir.mkdir(parents=True, exist_ok=True)
        record["updated"] = _now()
        path = self.path_for(record["cid"])
        fd, tmp = tempfile.mkstemp(dir=str(self.dir), prefix=".tmp-", suffix=".json")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(record, fh, ensure_ascii=False, indent=1)
            os.replace(tmp, path)   # atomic: a reader sees old or new, never half
        except BaseException:
            Path(tmp).unlink(missing_ok=True)
            raise

    # ---- public, each holding the per-conversation lock ----

    def load(self, cid: str) -> dict[str, Any]:
        """The record, or a fresh blank one. Never raises on a bad file."""
        with self.lock_for(cid):
            return self._read(cid) or blank(cid)

    def exists(self, cid: str) -> bool:
        return self.path_for(cid).is_file()

    def append(self, cid: str, question: str, replies: list[tuple[str, str]],
               *, interrupted: bool) -> dict[str, Any]:
        """Record one completed exchange. Called on the main loop."""
        with self.lock_for(cid):
            record = self._read(cid) or blank(cid)
            if not record["title"] and question:
                record["title"] = question[:120]
            record["exchanges"].append({
                "generation": int(record.get("generation", 0)),
                "question": question,
                "replies": [[who, text] for who, text in replies],
                "interrupted": bool(interrupted),
                "at": _now(),
            })
            self._write(record)
            return record

    def new_generation(self, cid: str) -> dict[str, Any]:
        """Reset: a boundary, not a delete. Called on the reader thread."""
        with self.lock_for(cid):
            record = self._read(cid) or blank(cid)
            record["generation"] = int(record.get("generation", 0)) + 1
            self._write(record)
            return record

    def forget(self, cid: str) -> None:
        """Genuinely delete - closing a tab for good, not resetting it."""
        with self.lock_for(cid):
            self.path_for(cid).unlink(missing_ok=True)

    def list(self) -> list[dict[str, Any]]:
        if not self.dir.is_dir():
            return []
        out = []
        for path in sorted(self.dir.glob("*.json")):
            record = self._read(path.stem)
            if record is None:
                continue
            live = [e for e in record["exchanges"]
                    if e.get("generation") == record.get("generation", 0)]
            out.append({
                "cid": record["cid"],
                "title": record.get("title") or "(untitled)",
                "updated": record.get("updated", ""),
                "generation": record.get("generation", 0),
                "exchanges": len(record["exchanges"]),
                "in_context": len([e for e in live if not e.get("interrupted")]),
            })
        return sorted(out, key=lambda r: r["updated"], reverse=True)


# ----------------------------------------------------------------------
# what actually reaches a prompt
# ----------------------------------------------------------------------


def prompt_exchanges(record: dict[str, Any], limit: int = CONTEXT_EXCHANGES) -> list[dict[str, Any]]:
    """The exchanges a prompt may see: current generation, not interrupted.

    Two exclusions, both deliberate. Pre-reset exchanges stay on disk for the
    transcript but a reset means the user wanted a clean slate. An interrupted
    exchange is half a discussion someone hit Stop on, and letting it become
    permanent context for the tab is not what Stop means.
    """
    generation = int(record.get("generation", 0))
    live = [
        e for e in record.get("exchanges", [])
        if int(e.get("generation", 0)) == generation and not e.get("interrupted")
    ]
    return live[-limit:] if limit else live


def display_exchanges(record: dict[str, Any]) -> list[dict[str, Any]]:
    """Everything, for rendering a reloaded tab - including what a reset retired."""
    return list(record.get("exchanges", []))


if __name__ == "__main__":  # a quick look at what is stored
    store = SessionStore()
    rows = store.list()
    print(f"{store.dir}\n")
    if not rows:
        print("no sessions yet")
    for row in rows:
        print(f"  {row['cid'][:12]:14} gen {row['generation']:<3} "
              f"{row['exchanges']:>3} exchange(s), {row['in_context']} in context   "
              f"{row['updated']}  {row['title'][:40]}")
