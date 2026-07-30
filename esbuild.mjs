import esbuild from "esbuild";

const watch = process.argv.includes("--watch");

/** The extension host bundle. The webview script stays a plain file in media/
 *  (no imports, CSP-nonced); only host code is bundled. */
const options = {
  entryPoints: ["src/extension.ts"],
  bundle: true,
  outfile: "dist/extension.js",
  external: ["vscode"],
  platform: "node",
  target: "node18",
  format: "cjs",
  minify: false,
  sourcemap: false,
  logLevel: "info",
};

if (watch) {
  const ctx = await esbuild.context(options);
  await ctx.watch();
} else {
  await esbuild.build(options);
}
