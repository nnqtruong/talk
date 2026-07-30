#!/usr/bin/env python3
"""Capture protocol fixtures from the running fake backend (#3).

Fixtures are recorded from the process, never transcribed from documentation -
the docstring once listed events that did not match behavior, which is exactly
the drift this script exists to prevent. Each fixture line is
{"dir": "in"|"out", "t": <ms since start>, "msg": {...}} so the TypeScript
consumer can replay both directions.

    python3 scripts/capture_fixtures.py     # rewrites tests/fixtures/*.jsonl
"""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "tests" / "fixtures"


class Recorder:
    def __init__(self, data_root: str) -> None:
        self.proc = subprocess.Popen(
            [sys.executable, "-X", "utf8", "-B", "-u",
             str(ROOT / "serve.py"), "--fake", "--data-root", data_root],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            cwd=str(ROOT), text=True, encoding="utf-8")
        self.start = time.monotonic()
        self.lines: list[dict] = []
        self.events: list[dict] = []
        self._lock = threading.Lock()
        threading.Thread(target=self._read, daemon=True).start()

    def _stamp(self, direction: str, msg: dict) -> None:
        with self._lock:
            self.lines.append({"dir": direction,
                               "t": round((time.monotonic() - self.start) * 1000),
                               "msg": msg})

    def _read(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            line = line.strip()
            if line:
                msg = json.loads(line)
                self._stamp("out", msg)
                self.events.append(msg)

    def send(self, msg: dict) -> None:
        self._stamp("in", msg)
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(msg, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def wait(self, predicate, timeout: float = 30.0) -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if any(predicate(e) for e in self.events):
                return
            time.sleep(0.02)
        raise SystemExit(f"fixture capture timed out; have {len(self.events)} events")

    def finish(self) -> list[dict]:
        assert self.proc.stdin is not None
        self.proc.stdin.close()
        self.proc.wait(timeout=10)
        return self.lines


def capture(name: str, script) -> None:
    with tempfile.TemporaryDirectory() as tmp:
        rec = Recorder(tmp)
        rec.wait(lambda e: e.get("event") == "ready")
        script(rec)
        lines = rec.finish()
    OUT.mkdir(parents=True, exist_ok=True)
    path = OUT / f"{name}.jsonl"
    path.write_text("\n".join(json.dumps(l, ensure_ascii=False) for l in lines) + "\n",
                    encoding="utf-8")
    print(f"  {path.relative_to(ROOT)}  ({len(lines)} lines)")


def done(rid):
    return lambda e: e.get("event") == "done" and e.get("id") == rid


def ask(rec, rid, question, cid="c", **settings):
    rec.send({"id": rid, "cmd": "ask", "conversationId": cid, "question": question,
              "settings": {"profile": "general", "rounds": 0, **settings}})


def flow_success(rec):
    ask(rec, 1, "What should we build first? Trả lời ngắn 👍", rounds=1)
    rec.wait(done(1))


def flow_dialogue(rec):
    ask(rec, 1, "Discuss briefly.", mode="dialogue", turns=2)
    rec.wait(done(1))


def flow_provider_failure(rec):
    ask(rec, 1, "[[fail:Fable]] does this hold?")
    rec.wait(done(1))


def flow_queued_and_cancel(rec):
    ask(rec, 1, "[[slow:Fable]] slow one", cid="a", mode="dialogue", turns=1, first="fable")
    rec.wait(lambda e: e.get("event") == "stage" and e.get("id") == 1)
    ask(rec, 2, "queued behind", cid="b")
    rec.wait(lambda e: e.get("event") == "queued" and e.get("id") == 2)
    rec.send({"id": 3, "cmd": "cancel", "target": 2})
    rec.wait(done(2))
    rec.send({"id": 4, "cmd": "cancel", "target": 1})
    rec.wait(done(1))
    rec.send({"id": 5, "cmd": "cancel", "target": 1})  # alreadyTerminal
    rec.wait(lambda e: e.get("event") == "cancelAck" and e.get("id") == 5)


def flow_sessions(rec):
    ask(rec, 1, "remember this", cid="life")
    rec.wait(done(1))
    rec.send({"id": 2, "cmd": "attach", "conversationId": "life"})
    rec.wait(lambda e: e.get("event") == "attached" and e.get("id") == 2)
    rec.send({"id": 3, "cmd": "reset", "conversationId": "life"})
    rec.wait(lambda e: e.get("event") == "reset" and e.get("id") == 3)
    rec.send({"id": 4, "cmd": "sessions"})
    rec.wait(lambda e: e.get("event") == "sessions" and e.get("id") == 4)
    rec.send({"id": 5, "cmd": "forget", "conversationId": "life"})
    rec.wait(lambda e: e.get("event") == "forgotten" and e.get("id") == 5)


def flow_bad_requests(rec):
    assert rec.proc.stdin is not None
    rec._stamp("in", {"_raw": "this is not json"})
    rec.proc.stdin.write("this is not json\n")
    rec.proc.stdin.flush()
    rec.wait(lambda e: e.get("event") == "error" and e.get("code") == "bad-json")
    rec.send({"id": 2, "cmd": "frobnicate"})
    rec.wait(lambda e: e.get("event") == "error" and e.get("id") == 2)
    rec.send({"id": 3, "cmd": "ask", "conversationId": "c", "question": "q",
              "settings": {"mode": "bogus"}})
    rec.wait(done(3))
    rec.send({"id": 4, "cmd": "ask", "conversationId": "c", "question": "  "})
    rec.wait(done(4))
    rec.send({"id": 5, "cmd": "ping"})
    rec.wait(lambda e: e.get("event") == "pong" and e.get("id") == 5)


FLOWS = {
    "success-parallel": flow_success,
    "success-dialogue": flow_dialogue,
    "provider-failure": flow_provider_failure,
    "queued-and-cancel": flow_queued_and_cancel,
    "session-lifecycle": flow_sessions,
    "bad-requests": flow_bad_requests,
}

if __name__ == "__main__":
    print("capturing protocol fixtures from serve.py --fake:")
    for name, script in FLOWS.items():
        capture(name, script)
