import { test } from "node:test";
import * as assert from "node:assert/strict";
import { renderMarkdown } from "../markdown";

test("script tags and event handlers arrive inert", () => {
  const html = renderMarkdown('<script>alert(1)</script> <img src=x onerror=alert(1)> hello');
  assert.ok(!html.includes("<script"), "script tag must be escaped");
  assert.ok(!html.includes("<img"), "img tag must be escaped");
  assert.ok(html.includes("&lt;script&gt;"));
});

test("dangerous link schemes render as plain text", () => {
  for (const url of ["command:workbench.action.terminal.new", "javascript:alert(1)",
                     "vscode://file/etc/passwd", "file:///etc/passwd", "data:text/html,hi"]) {
    const html = renderMarkdown(`[click me](${url})`);
    assert.ok(!html.includes("<a "), `${url} must not become a link`);
  }
});

test("https links survive with only an href attribute", () => {
  const html = renderMarkdown("[docs](https://example.com/a?b=c&d=e)");
  assert.match(html, /<a href="https:\/\/example\.com\/a\?b=c&amp;d=e">docs<\/a>/);
  assert.ok(!/on\w+=/.test(html));
});

test("code fences preserve content verbatim and escaped", () => {
  const html = renderMarkdown("```\n<b>not bold</b> & stuff\n```");
  assert.ok(html.includes("<pre><code>&lt;b&gt;not bold&lt;/b&gt; &amp; stuff</code></pre>"));
});

test("basic structure: headings, lists, bold, inline code, blockquote", () => {
  const html = renderMarkdown("## Title\n\n- one\n- **two**\n\n> quoted\n\n`code` and *emph*");
  assert.ok(html.includes("<h4>Title</h4>"));
  assert.ok(html.includes("<ul><li>one</li><li><strong>two</strong></li></ul>"));
  assert.ok(html.includes("<blockquote>quoted</blockquote>"));
  assert.ok(html.includes("<code>code</code>"));
  assert.ok(html.includes("<em>emph</em>"));
});

test("only whitelisted markup appears in output", () => {
  const hostile = 'text <iframe src="https://x"></iframe> <style>*{display:none}</style> <a href="https://ok">x</a>';
  const html = renderMarkdown(hostile);
  assert.ok(!html.includes("<iframe"));
  assert.ok(!html.includes("<style"));
  // The raw <a> the model wrote is escaped; only renderer-made links exist.
  assert.ok(html.includes("&lt;a href="));
});
