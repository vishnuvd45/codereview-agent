/** Starts VS Code (downloaded into .vscode-test/) with this extension and runs test/suite in it. */
import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { runTests } from "@vscode/test-electron";

async function main(): Promise<void> {
  const root = path.resolve(__dirname, "../..");
  const folder = fs.realpathSync(fs.mkdtempSync(path.join(os.tmpdir(), "cr-")));
  fs.writeFileSync(path.join(folder, "users.py"), "def find(db, q, name):\n    return db.execute(q % name)\n");
  const user = fs.mkdtempSync(path.join(os.tmpdir(), "cu-"));
  await runTests({
    version: process.env.VSCODE_VERSION ?? "stable", extensionDevelopmentPath: root, extensionTestsPath: path.join(__dirname, "suite", "index"),
    launchArgs: [folder, "--disable-extensions", "--disable-workspace-trust", "--disable-gpu", "--no-sandbox", `--user-data-dir=${user}`],
  });
}

main().catch((e) => { console.error(e); process.exit(1); });
