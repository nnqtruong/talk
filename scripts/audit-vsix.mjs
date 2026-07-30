#!/usr/bin/env node
/** VSIX content gate (#10): required runtime assets present, private/dev
 *  artifacts absent. Fails loudly either way. Audits the real archive when a
 *  .vsix path is given; otherwise audits `vsce ls` (what would be packaged).
 *
 *      node scripts/audit-vsix.mjs [path/to.vsix]
 */
import { execFileSync } from "node:child_process";
import * as fs from "node:fs";
import * as zlib from "node:zlib";

const REQUIRED = [
  "extension/serve.py",
  "extension/chat.py",
  "extension/duet.py",
  "extension/sessions.py",
  "extension/personas/fable.md",
  "extension/personas/sol.md",
  "extension/dist/extension.js",
  "extension/assets/icon.png",
  "extension/media/main.js",
  "extension/media/main.css",
  "extension/docs/privacy.md",
  "extension/package.json",
];

const FORBIDDEN = [
  /\.git\//, /__pycache__/, /\.pyc$/, /node_modules\//, /out-test\//,
  /README\.source\.md/, /tests?\//, /\.env/, /\.vsix$/, /src\//,
  /threat-model\.md/, /_repro\.py/, /\.lock$/, /sessions\/.*\.json$/,
];

/** Minimal zip central-directory reader — stdlib only, enough to list names. */
function zipEntries(file) {
  const buf = fs.readFileSync(file);
  const names = [];
  // Find end-of-central-directory record.
  let eocd = -1;
  for (let i = buf.length - 22; i >= 0 && i > buf.length - 65558; i--) {
    if (buf.readUInt32LE(i) === 0x06054b50) { eocd = i; break; }
  }
  if (eocd === -1) throw new Error("not a zip: no EOCD record");
  let offset = buf.readUInt32LE(eocd + 16);
  const count = buf.readUInt16LE(eocd + 10);
  for (let n = 0; n < count; n++) {
    if (buf.readUInt32LE(offset) !== 0x02014b50) throw new Error("bad central directory");
    const nameLength = buf.readUInt16LE(offset + 28);
    const extraLength = buf.readUInt16LE(offset + 30);
    const commentLength = buf.readUInt16LE(offset + 32);
    names.push(buf.toString("utf-8", offset + 46, offset + 46 + nameLength));
    offset += 46 + nameLength + extraLength + commentLength;
  }
  return names;
}

function manifestList() {
  const out = execFileSync("npx", ["--no-install", "vsce", "ls", "--no-dependencies"],
    { encoding: "utf-8" });
  // vsce ls prints repo-relative paths; normalize to the archive layout.
  return out.split("\n").map((l) => l.trim()).filter(Boolean)
    .map((l) => `extension/${l}`);
}

const target = process.argv[2];
const entries = target ? zipEntries(target) : manifestList();
const source = target ?? "vsce ls (pre-package manifest)";

const problems = [];
for (const required of REQUIRED) {
  if (!entries.includes(required)) problems.push(`MISSING required: ${required}`);
}
for (const entry of entries) {
  for (const pattern of FORBIDDEN) {
    if (pattern.test(entry)) problems.push(`FORBIDDEN present: ${entry} (${pattern})`);
  }
}
// Nothing executable beyond the expected text/JS/Python payloads.
for (const entry of entries) {
  if (/\.(exe|dll|dylib|so|node|sh)$/.test(entry)) {
    problems.push(`UNEXPECTED executable content: ${entry}`);
  }
}

console.log(`audited ${entries.length} entries from ${source}`);
if (problems.length) {
  for (const p of problems) console.error("  " + p);
  process.exit(1);
}
console.log("VSIX audit: ok");
