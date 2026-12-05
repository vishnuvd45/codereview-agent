// Test harness for JavaScript and TypeScript (runs inside the sandbox).
// Loads target.js / target.ts into this Node process, then runs every test("name", fn) from tests_gen.js.
"use strict";
const fs = require("fs");
const path = require("path");
const vm = require("vm");
const { createRequire } = require("module");

const MARKER = "__CRA_RESULTS__";
const here = __dirname;
const lang = process.argv[2] || "javascript";
const targetName = lang === "typescript" ? "target.ts" : "target.js";
const results = [];
const tests = [];
const realConsole = { ...console };
const quiet = () => { for (const k of ["log", "info", "warn", "error", "debug"]) console[k] = () => {}; };
const loud = () => Object.assign(console, realConsole);

// ES module syntax -> plain script, keeping every line on the same line number.
function toScript(src) {
  return src
    .replace(/^(\s*)import\s+\*\s+as\s+([\w$]+)\s+from\s+(['"][^'"]+['"]);?/gm, "$1const $2 = require($3);")
    .replace(/^(\s*)import\s+([\w$]+)\s*,\s*\{([^}]*)\}\s*from\s+(['"][^'"]+['"]);?/gm,
      (m, sp, def, named, mod) => `${sp}const ${def} = __craDefault(require(${mod})); const {${named.replace(/\s+as\s+/g, ": ")}} = require(${mod});`)
    .replace(/^(\s*)import\s+\{([^}]*)\}\s*from\s+(['"][^'"]+['"]);?/gm,
      (m, sp, named, mod) => `${sp}const {${named.replace(/\s+as\s+/g, ": ")}} = require(${mod});`)
    .replace(/^(\s*)import\s+([\w$]+)\s+from\s+(['"][^'"]+['"]);?/gm, "$1const $2 = __craDefault(require($3));")
    .replace(/^(\s*)import\s+(['"][^'"]+['"]);?/gm, "$1require($2);")
    .replace(/^(\s*)export\s+default\s+(async\s+function|function|class)\b/gm, "$1$2")
    .replace(/^(\s*)export\s+default\s+/gm, "$1var __craDefaultExport = ")
    .replace(/^(\s*)export\s+(async\s+function|function|class|const|let|var)\b/gm, "$1$2")
    .replace(/^(\s*)export\s*\{[^}]*\}\s*(from\s+['"][^'"]+['"])?;?/gm, "$1");
}

function where(err) {
  const m = String((err && err.stack) || "").match(/target\.(?:js|ts):(\d+)/);
  return m ? ` (${targetName} line ${m[1]})` : "";
}
const describe = (e) => `${(e && e.name) || "Error"}: ${(e && e.message) || String(e)}`;

global.__craDefault = (m) => (m && m.__esModule && "default" in m ? m.default : m);
global.assert = require("assert");
global.test = global.it = (name, fn) => tests.push({ name: String(name), fn });
global.describe = (name, fn) => fn();
global.require = createRequire(path.join(here, targetName));
global.module = { exports: {} };
global.exports = global.module.exports;

function load(file, label, transform) {
  try {
    let src = fs.readFileSync(path.join(here, file), "utf8");
    if (transform) src = transform(src);
    quiet();
    vm.runInThisContext(toScript(src), { filename: file, timeout: 5000 });
    return true;
  } catch (e) {
    const env = e && e.code === "MODULE_NOT_FOUND";
    results.push({ name: label, ok: false, error: describe(e) + where(e), kind: env ? "environment" : "error" });
    return false;
  } finally {
    loud();
  }
}

function stripTypes(src) {
  const mod = require("module");
  if (typeof mod.stripTypeScriptTypes !== "function") throw new Error("TypeScript tests need Node 22.13 or newer");
  try { return mod.stripTypeScriptTypes(src, { mode: "strip" }); }
  catch (e) { return mod.stripTypeScriptTypes(src, { mode: "transform" }); }
}

(async () => {
  if (load(targetName, "load file", lang === "typescript" ? stripTypes : null)) load("tests_gen.js", "load tests");
  for (const t of tests) {
    quiet();
    try {
      global.__craCurrent = t.fn;
      const r = vm.runInThisContext("__craCurrent()", { timeout: 3000 });
      if (r && typeof r.then === "function") {
        await Promise.race([r, new Promise((_, rej) => setTimeout(() => rej(new Error("Timeout: test ran longer than 3s")), 3000))]);
      }
      results.push({ name: t.name, ok: true, error: "" });
    } catch (e) {
      const msg = e && e.code === "ERR_ASSERTION" ? `AssertionError: ${e.message}`
        : e && e.code === "ERR_SCRIPT_EXECUTION_TIMEOUT" ? "Timeout: test ran longer than 3s" : describe(e);
      results.push({ name: t.name, ok: false, error: (msg + where(e)).slice(0, 400) });
    } finally {
      loud();
    }
  }
  process.stdout.write(MARKER + JSON.stringify(results) + "\n");
  process.exit(results.some((r) => !r.ok) ? 1 : 0);
})();
