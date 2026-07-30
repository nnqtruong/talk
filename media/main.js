/* Duet webview: applies ops from the extension host, sends intent back.
 * No logic lives here beyond DOM assembly — the host reducer decides
 * everything, and all model text arrives pre-sanitized. */
/* eslint-env browser */
(function () {
  "use strict";
  const vscode = acquireVsCodeApi();
  const cid = document.body.dataset.cid;
  vscode.setState({ cid });

  const log = document.getElementById("log");
  const statusline = document.getElementById("statusline");
  const composer = document.getElementById("composer");
  const sendBtn = document.getElementById("send");
  const stopBtn = document.getElementById("stop");
  const resetBtn = document.getElementById("reset");
  const forgetBtn = document.getElementById("forget");

  const streams = new Map(); // "reqId speaker" -> streaming <div>

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined) node.textContent = text;
    return node;
  }

  function append(node) {
    const stick = log.scrollHeight - log.scrollTop - log.clientHeight < 60;
    log.appendChild(node);
    if (stick) log.scrollTop = log.scrollHeight;
  }

  function bubble(speaker) {
    const wrap = el("div", "bubble " + (speaker === "Fable" ? "fable" : speaker === "Sol" ? "sol" : "plain"));
    wrap.appendChild(el("div", "speaker", speaker));
    return wrap;
  }

  function streamFor(requestId, speaker) {
    const key = requestId + " " + speaker;
    let body = streams.get(key);
    if (!body) {
      const wrap = bubble(speaker);
      body = el("div", "body streaming");
      wrap.appendChild(body);
      append(wrap);
      streams.set(key, body);
    }
    return body;
  }

  function setPhase(phase) {
    const busy = phase === "running" || phase === "queued" || phase === "stopping";
    sendBtn.disabled = busy;
    stopBtn.disabled = !busy || phase === "stopping";
    composer.setAttribute("aria-busy", busy ? "true" : "false");
  }

  const handlers = {
    question(op) {
      const wrap = el("div", "bubble user");
      wrap.appendChild(el("div", "speaker", "You"));
      wrap.appendChild(el("div", "body", op.text));
      append(wrap);
    },
    stage(op) {
      append(el("div", "stage", op.stage + (op.status ? " — " + op.status : "")));
    },
    delta(op) {
      streamFor(op.requestId, op.speaker).textContent += op.text;
    },
    message(op) {
      const key = op.requestId + " " + op.speaker;
      const existing = streams.get(key);
      streams.delete(key);
      const wrap = existing ? existing.parentElement : bubble(op.speaker);
      if (existing) existing.remove();
      for (const note of op.narration || []) {
        wrap.appendChild(el("div", "narration", note));
      }
      const body = el("div", "body");
      body.innerHTML = op.html; // sanitized by the host renderer
      wrap.appendChild(body);
      if (op.meta) wrap.appendChild(el("div", "meta", op.meta));
      if (!existing) append(wrap);
    },
    speakerError(op) {
      const key = op.requestId + " " + op.speaker;
      streams.delete(key);
      append(el("div", "note error", op.speaker + ": " + op.text));
    },
    terminal(op) {
      streams.clear();
      const chip = el("div", "terminal " + op.status,
        op.status === "complete" ? "✓ complete"
          : op.status === "cancelled" ? "◼ cancelled" : "✕ failed");
      if (op.detail) chip.appendChild(el("span", "detail", " — " + op.detail));
      append(chip);
    },
    status(op) {
      statusline.textContent = op.text || "";
      setPhase(op.phase);
    },
    note(op) {
      append(el("div", "note " + op.kind, op.text));
    },
    history(op) {
      log.textContent = "";
      streams.clear();
      let generation = -1;
      for (const exchange of op.exchanges) {
        if (exchange.generation !== generation && generation !== -1) {
          append(el("div", "boundary", "— context reset —"));
        }
        generation = exchange.generation;
        handlers.question({ text: exchange.question });
        for (const pair of exchange.replies) {
          const wrap = bubble(pair[0]);
          wrap.appendChild(el("div", "body", pair[1]));
          append(wrap);
        }
        if (exchange.status !== "complete") {
          handlers.terminal({ status: exchange.status, detail: exchange.reason || "not part of future context" });
        }
      }
      if (op.exchanges.length) {
        append(el("div", "note info", op.inContext + " exchange(s) in prompt context"));
      }
    },
    resetBoundary() {
      append(el("div", "boundary", "— context reset —"));
    },
  };

  window.addEventListener("message", (event) => {
    const message = event.data;
    if (!message || message.type !== "ops") return;
    for (const op of message.ops) {
      const handler = handlers[op.op];
      if (handler) handler(op);
    }
  });

  function send() {
    const text = composer.value.trim();
    if (!text) return;
    composer.value = "";
    vscode.postMessage({ type: "send", text });
  }

  sendBtn.addEventListener("click", send);
  stopBtn.addEventListener("click", () => vscode.postMessage({ type: "stop" }));
  resetBtn.addEventListener("click", () => vscode.postMessage({ type: "reset" }));
  forgetBtn.addEventListener("click", () => vscode.postMessage({ type: "forget" }));
  composer.addEventListener("keydown", (event) => {
    if (event.key === "Enter" && !event.shiftKey) {
      event.preventDefault();
      if (!sendBtn.disabled) send();
    }
  });

  vscode.postMessage({ type: "ready" });
  composer.focus();
})();
