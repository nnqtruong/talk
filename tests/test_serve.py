"""Process-level protocol suite (#2/#3): serve.py --fake over real pipes.

Zero provider calls, zero writes outside a temp data root. The spawn uses the
same deterministic flags the extension supervisor uses (-X utf8 -B -u), so the
suite also pins the encoding contract on every platform it runs on.
"""

import json
import os
import queue
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import sessions

NON_ASCII = "Bạn khỏe không? 你好 👋 “quote”"


class Backend:
    def __init__(self, data_root: str) -> None:
        self.proc = subprocess.Popen(
            [sys.executable, "-X", "utf8", "-B", "-u",
             str(ROOT / "serve.py"), "--fake", "--data-root", data_root],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            cwd=str(ROOT), text=True, encoding="utf-8",
            # Inherit the real environment (Windows Python needs SystemRoot,
            # APPDATA, TEMP, ... to even start) and overlay the same encoding
            # contract the extension supervisor pins.
            env={**os.environ, "PYTHONUTF8": "1", "PYTHONIOENCODING": "utf-8",
                 "PYTHONDONTWRITEBYTECODE": "1"},
        )
        self.events: list[dict] = []
        self.queue: queue.Queue = queue.Queue()
        self.raw_ok = True
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self) -> None:
        assert self.proc.stdout is not None
        for line in self.proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                self.raw_ok = False  # stdout must be protocol-only
                continue
            self.events.append(event)
            self.queue.put(event)

    def send(self, obj: dict) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps(obj, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()

    def wait_for(self, predicate, timeout: float = 20.0) -> dict:
        deadline = time.monotonic() + timeout
        for event in list(self.events):
            if predicate(event):
                return event
        while time.monotonic() < deadline:
            try:
                event = self.queue.get(timeout=0.2)
            except queue.Empty:
                continue
            if predicate(event):
                return event
        raise AssertionError(
            f"event not seen within {timeout}s; got: "
            + "\n".join(json.dumps(e)[:160] for e in self.events[-12:]))

    def done_events(self, request_id) -> list[dict]:
        return [e for e in self.events
                if e.get("event") == "done" and e.get("id") == request_id]

    def close(self) -> int:
        if self.proc.stdin:
            try:
                self.proc.stdin.close()
            except OSError:
                pass
        try:
            return self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            self.proc.kill()
            return -1


def ask(backend: Backend, request_id, question: str, cid: str = "c",
        **settings) -> None:
    backend.send({"id": request_id, "cmd": "ask", "conversationId": cid,
                  "question": question,
                  "settings": {"profile": "general", "rounds": 0, **settings}})


class ProtocolSuite(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.b = Backend(self.tmp.name)
        self.ready = self.b.wait_for(lambda e: e.get("event") == "ready")

    def tearDown(self) -> None:
        code = self.b.close()
        self.assertTrue(self.b.raw_ok, "non-JSON leaked onto protocol stdout")
        self.assertEqual(code, 0, "backend did not exit cleanly on EOF")
        self.tmp.cleanup()

    # ---- handshake ----

    def test_handshake_is_first_and_versioned(self):
        self.assertEqual(self.b.events[0]["event"], "ready")
        self.assertEqual(self.ready["protocolVersion"], 1)
        self.assertEqual(self.ready["protocolStatus"], "draft")
        self.assertTrue(self.ready["backendVersion"])
        self.assertIn("statusModel", self.ready["capabilities"])
        self.assertTrue(self.ready["fake"])
        self.assertIn("claude", self.ready["providers"])
        self.assertIn(Path(self.tmp.name).resolve(),
                      Path(self.ready["sessionsDir"]).resolve().parents)

    # ---- ask lifecycle ----

    def test_parallel_ask_completes_with_single_terminal(self):
        ask(self.b, 1, "how should we test this?")
        done = self.b.wait_for(lambda e: e.get("event") == "done" and e.get("id") == 1)
        self.assertEqual(done["status"], "complete")
        speakers = {e.get("speaker") for e in self.b.events if e.get("event") == "message"}
        self.assertEqual(speakers, {"Fable", "Sol"})
        self.assertEqual(len(self.b.done_events(1)), 1)
        record = sessions.SessionStore(Path(self.tmp.name) / "sessions").load("c")
        self.assertEqual(sessions.display_exchanges(record)[0]["status"], "complete")
        self.assertEqual(len(sessions.prompt_exchanges(record)), 1)

    def test_dialogue_ask_completes(self):
        ask(self.b, 2, "one turn each", mode="dialogue", turns=2)
        done = self.b.wait_for(lambda e: e.get("event") == "done" and e.get("id") == 2)
        self.assertEqual(done["status"], "complete")
        stages = [e["stage"] for e in self.b.events if e.get("event") == "stage"]
        self.assertIn("Turn 1", stages)
        self.assertIn("Turn 2", stages)

    def test_non_ascii_roundtrip(self):
        ask(self.b, 3, NON_ASCII, cid="unicode")
        done = self.b.wait_for(lambda e: e.get("event") == "done" and e.get("id") == 3)
        self.assertEqual(done["status"], "complete")
        self.b.send({"id": 4, "cmd": "attach", "conversationId": "unicode"})
        attached = self.b.wait_for(lambda e: e.get("event") == "attached" and e.get("id") == 4)
        self.assertEqual(attached["exchanges"][0]["question"], NON_ASCII)

    # ---- failure semantics (#2) ----

    def test_provider_failure_is_terminal_failed_and_never_context(self):
        ask(self.b, 5, "[[fail:Fable]] does this hold?", cid="failing")
        done = self.b.wait_for(lambda e: e.get("event") == "done" and e.get("id") == 5)
        self.assertEqual(done["status"], "failed")
        self.assertIn("Fable", done.get("reason", ""))
        errors = [e for e in self.b.events if e.get("event") == "error" and e.get("id") == 5]
        self.assertTrue(errors, "speaker failure should emit an informational error event")
        self.assertEqual(len(self.b.done_events(5)), 1)
        record = sessions.SessionStore(Path(self.tmp.name) / "sessions").load("failing")
        shown = sessions.display_exchanges(record)
        if shown:  # partial output persisted for display only
            self.assertEqual(shown[0]["status"], "failed")
        self.assertEqual(sessions.prompt_exchanges(record), [],
                         "a failed exchange must never enter prompt context")

    def test_dialogue_failure_stops_the_run(self):
        ask(self.b, 6, "[[fail:Fable]] opening", mode="dialogue", turns=4, first="fable")
        done = self.b.wait_for(lambda e: e.get("event") == "done" and e.get("id") == 6)
        self.assertEqual(done["status"], "failed")
        turns = [e for e in self.b.events if e.get("event") == "stage"
                 and str(e.get("stage", "")).startswith("Turn")]
        self.assertEqual(len(turns), 1, "no further turns after a failed speaker")

    def test_failure_beats_sibling_teardown_in_status(self):
        # Sol fails; Fable is slow and gets wound down internally. The recorded
        # cause must be the Sol failure, not a cancellation.
        ask(self.b, 7, "[[fail:Sol]] [[slow:Fable]] precedence", cid="prec")
        done = self.b.wait_for(lambda e: e.get("event") == "done" and e.get("id") == 7)
        self.assertEqual(done["status"], "failed")
        self.assertIn("Sol", done.get("reason", ""))

    # ---- cancellation (#2/#3) ----

    def test_cancel_active_ask(self):
        ask(self.b, 8, "[[slow:Fable]] take your time", mode="dialogue", turns=1, first="fable")
        self.b.wait_for(lambda e: e.get("event") == "stage" and e.get("id") == 8)
        self.b.send({"id": 9, "cmd": "cancel", "target": 8, "conversationId": "c"})
        ack = self.b.wait_for(lambda e: e.get("event") == "cancelAck" and e.get("id") == 9)
        self.assertEqual(ack["result"], "signalled")
        done = self.b.wait_for(lambda e: e.get("event") == "done" and e.get("id") == 8)
        self.assertEqual(done["status"], "cancelled")
        self.assertEqual(len(self.b.done_events(8)), 1)

    def test_queued_cancel_yields_exactly_one_terminal(self):
        ask(self.b, 10, "[[slow:Fable]] long", cid="a", mode="dialogue", turns=1, first="fable")
        self.b.wait_for(lambda e: e.get("event") == "stage" and e.get("id") == 10)
        ask(self.b, 11, "queued behind", cid="b")
        queued = self.b.wait_for(lambda e: e.get("event") == "queued" and e.get("id") == 11)
        self.assertEqual(queued["position"], 1)
        self.b.send({"id": 12, "cmd": "cancel", "target": 11})
        done11 = self.b.wait_for(lambda e: e.get("event") == "done" and e.get("id") == 11)
        self.assertEqual(done11["status"], "cancelled")
        # Unblock the queue and prove request 11 is discarded silently while a
        # later ask on the same tab still works: the queue is not poisoned.
        self.b.send({"id": 13, "cmd": "cancel", "target": 10})
        self.b.wait_for(lambda e: e.get("event") == "done" and e.get("id") == 10)
        ask(self.b, 14, "after the storm", cid="b")
        done14 = self.b.wait_for(lambda e: e.get("event") == "done" and e.get("id") == 14)
        self.assertEqual(done14["status"], "complete")
        self.assertEqual(len(self.b.done_events(11)), 1)

    def test_cancel_ack_covers_unknown_and_settled(self):
        self.b.send({"id": 20, "cmd": "cancel", "target": 999})
        ack = self.b.wait_for(lambda e: e.get("event") == "cancelAck" and e.get("id") == 20)
        self.assertEqual(ack["result"], "notFound")
        ask(self.b, 21, "quick one")
        self.b.wait_for(lambda e: e.get("event") == "done" and e.get("id") == 21)
        self.b.send({"id": 22, "cmd": "cancel", "target": 21})
        ack = self.b.wait_for(lambda e: e.get("event") == "cancelAck" and e.get("id") == 22)
        self.assertEqual(ack["result"], "alreadyTerminal")

    # ---- validation (#3) ----

    def test_invalid_settings_fail_the_ask_not_the_server(self):
        self.b.send({"id": 30, "cmd": "ask", "conversationId": "c", "question": "q",
                     "settings": {"mode": "bogus"}})
        done = self.b.wait_for(lambda e: e.get("event") == "done" and e.get("id") == 30)
        self.assertEqual(done["status"], "failed")
        self.assertEqual(done["code"], "invalid-settings")
        self.b.send({"id": 31, "cmd": "ping"})
        self.b.wait_for(lambda e: e.get("event") == "pong" and e.get("id") == 31)

    def test_out_of_range_and_wrong_type_settings(self):
        for bad in ({"rounds": 99}, {"timeout": 1}, {"turns": "many"},
                    {"context": "not-a-list"}, {"profile": "cooking"}):
            self.b.send({"id": 32, "cmd": "ask", "conversationId": "c",
                         "question": "q", "settings": {"profile": "general", **bad}})
            done = self.b.wait_for(lambda e: e.get("event") == "done" and e.get("id") == 32)
            self.assertEqual((done["status"], done["code"]), ("failed", "invalid-settings"), bad)
            self.b.events.clear()

    def test_software_profile_requires_a_repo(self):
        self.b.send({"id": 33, "cmd": "ask", "conversationId": "c", "question": "q",
                     "settings": {"profile": "software"}})
        done = self.b.wait_for(lambda e: e.get("event") == "done" and e.get("id") == 33)
        self.assertEqual(done["status"], "failed")
        self.assertIn("repository", done["reason"])

    def test_empty_question_and_malformed_input(self):
        self.b.send({"id": 34, "cmd": "ask", "conversationId": "c", "question": "  "})
        done = self.b.wait_for(lambda e: e.get("event") == "done" and e.get("id") == 34)
        self.assertEqual((done["status"], done["code"]), ("failed", "invalid-request"))
        assert self.b.proc.stdin is not None
        self.b.proc.stdin.write("this is not json\n")
        self.b.proc.stdin.flush()
        err = self.b.wait_for(lambda e: e.get("event") == "error" and e.get("code") == "bad-json")
        self.assertIn("bad JSON", err["message"])
        self.b.send({"id": 35, "cmd": "frobnicate"})
        err = self.b.wait_for(lambda e: e.get("event") == "error" and e.get("id") == 35)
        self.assertEqual(err["code"], "unknown-command")

    # ---- sessions over the wire (#3/#8) ----

    def test_attach_reset_forget_with_correlation(self):
        ask(self.b, 40, "remember me", cid="life")
        self.b.wait_for(lambda e: e.get("event") == "done" and e.get("id") == 40)
        self.b.send({"id": 41, "cmd": "attach", "conversationId": "life"})
        attached = self.b.wait_for(lambda e: e.get("event") == "attached" and e.get("id") == 41)
        self.assertTrue(attached["restored"])
        self.assertEqual(attached["inContext"], 1)
        self.b.send({"id": 42, "cmd": "reset", "conversationId": "life"})
        reset = self.b.wait_for(lambda e: e.get("event") == "reset" and e.get("id") == 42)
        self.assertEqual(reset["generation"], 1)
        self.b.send({"id": 43, "cmd": "attach", "conversationId": "life"})
        attached = self.b.wait_for(lambda e: e.get("event") == "attached" and e.get("id") == 43)
        self.assertEqual(attached["inContext"], 0, "reset excludes prior generation")
        self.assertTrue(attached["exchanges"], "reset keeps history visible")
        self.b.send({"id": 44, "cmd": "sessions"})
        listing = self.b.wait_for(lambda e: e.get("event") == "sessions" and e.get("id") == 44)
        self.assertTrue(any(s["cid"] == "life" for s in listing["sessions"]))
        self.b.send({"id": 45, "cmd": "forget", "conversationId": "life"})
        self.b.wait_for(lambda e: e.get("event") == "forgotten" and e.get("id") == 45)
        store = sessions.SessionStore(Path(self.tmp.name) / "sessions")
        self.assertFalse(store.exists("life"))

    def test_unreadable_session_surfaces_and_survives(self):
        store_dir = Path(self.tmp.name) / "sessions"
        store_dir.mkdir(parents=True, exist_ok=True)
        (store_dir / "corrupt.json").write_text("{broken", encoding="utf-8")
        self.b.send({"id": 50, "cmd": "attach", "conversationId": "corrupt"})
        attached = self.b.wait_for(lambda e: e.get("event") == "attached" and e.get("id") == 50)
        self.assertIn("loadError", attached)
        ask(self.b, 51, "write over?", cid="corrupt")
        self.b.wait_for(lambda e: e.get("event") == "done" and e.get("id") == 51)
        self.assertTrue(list(store_dir.glob("corrupt.unreadable-*.json.bak")),
                        "original unreadable file must be preserved")


if __name__ == "__main__":
    unittest.main()
