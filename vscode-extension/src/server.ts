/** Starts and stops the Python server. The extension does not contain it: it is a copy of the repository on this machine. */
import { spawn, type ChildProcess } from "node:child_process";
import * as fs from "node:fs";
import * as path from "node:path";
import { type Client, localUrl, ServerError } from "./client";

export interface Launch { command: string; args: string[]; cwd: string; env: Record<string, string> }

/** What is started, with a message for the person when something is missing. */
export function launch(agentPath: string, pythonPath: string, serverUrl: string, provider: string, exists: (p: string) => boolean = fs.existsSync, windows = process.platform === "win32"): Launch {
  if (!agentPath) { throw new ServerError("Set codereview.agentPath to the folder of codereview-agent on this machine"); }
  if (!exists(path.join(agentPath, "app", "main.py"))) { throw new ServerError(`${agentPath} is not a copy of codereview-agent (app/main.py is missing)`); }
  const venvs = ["venv", ".venv"].map((v) => (windows ? path.join(agentPath, v, "Scripts", "python.exe") : path.join(agentPath, v, "bin", "python")));
  const command = pythonPath || venvs.find(exists) || (windows ? "python" : "python3");
  const port = new URL(localUrl(serverUrl)).port || "80";
  return { command, args: ["-m", "uvicorn", "app.main:app", "--host", "127.0.0.1", "--port", port], cwd: agentPath, env: provider && provider !== "auto" ? { LLM_PROVIDER: provider } : {} };
}

export class Server {
  private child: ChildProcess | undefined;

  constructor(private readonly client: Client, private readonly log: (text: string) => void) {}

  get running(): boolean { return this.child !== undefined; }

  /** Resolves when the server answers. */
  async start(l: Launch, seconds = 60): Promise<void> {
    if (this.child) { return; }
    this.log(`> ${l.command} ${l.args.join(" ")}\n`);
    const child = spawn(l.command, l.args, { cwd: l.cwd, env: { ...process.env, ...l.env, PYTHONUNBUFFERED: "1" }, stdio: ["ignore", "pipe", "pipe"], windowsHide: true });
    this.child = child;
    let end = "";
    child.stdout.on("data", (d: Buffer) => this.log(d.toString()));
    child.stderr.on("data", (d: Buffer) => this.log(d.toString()));
    child.on("error", (e) => { end = e.message; this.child = undefined; });
    child.on("exit", (code) => { end ||= `it ended with code ${code ?? "?"}`; this.child = undefined; this.log(`The server ended (${code ?? "stopped"})\n`); });
    for (let i = 0; i < seconds * 2; i++) {
      if (end) { throw new ServerError(`The server did not start: ${end}. See the CodeReview output.`); }
      try { await this.client.status(); return; } catch (e) { if (!(e instanceof ServerError) || !e.offline) { this.stop(); throw e; } }
      await new Promise((done) => setTimeout(done, 500));
    }
    this.stop();
    throw new ServerError(`The server did not answer in ${seconds} seconds. See the CodeReview output.`);
  }

  stop(): boolean {
    const child = this.child;
    this.child = undefined;
    return child?.kill() ?? false;
  }
}
