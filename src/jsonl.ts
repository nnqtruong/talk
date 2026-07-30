/** JSONL framing over a byte stream (#5).
 *
 *  Chunks arrive split anywhere — mid-line, mid-multibyte-character — so bytes
 *  are decoded statefully (TextDecoder stream mode) and lines are only parsed
 *  at newline boundaries. Malformed lines are surfaced, never thrown, and
 *  never kill the stream. */

export interface JsonlSink {
  onMessage(message: Record<string, unknown>): void;
  onMalformed?(line: string): void;
}

export class LineDecoder {
  private decoder = new TextDecoder("utf-8");
  private buffer = "";

  constructor(private readonly sink: JsonlSink) {}

  push(chunk: Uint8Array): void {
    this.buffer += this.decoder.decode(chunk, { stream: true });
    this.drain(false);
  }

  /** Flush any trailing unterminated line at EOF. */
  end(): void {
    this.buffer += this.decoder.decode();
    this.drain(true);
  }

  private drain(final: boolean): void {
    for (;;) {
      const nl = this.buffer.indexOf("\n");
      if (nl === -1) {
        if (final && this.buffer.trim()) {
          this.emit(this.buffer);
          this.buffer = "";
        }
        return;
      }
      const line = this.buffer.slice(0, nl);
      this.buffer = this.buffer.slice(nl + 1);
      if (line.trim()) this.emit(line);
    }
  }

  private emit(line: string): void {
    let parsed: unknown;
    try {
      parsed = JSON.parse(line);
    } catch {
      this.sink.onMalformed?.(line);
      return;
    }
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
      this.sink.onMessage(parsed as Record<string, unknown>);
    } else {
      this.sink.onMalformed?.(line);
    }
  }
}
