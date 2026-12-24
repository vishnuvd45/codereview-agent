# CodeReview Agent for VS Code

Reviews code with the [CodeReview Agent](https://github.com/vishnuvd45/codereview-agent) that runs **on your own machine**. The extension only talks to
`localhost`; with the default model server (Ollama) no code leaves your machine.

![The list of findings and a squiggle](https://raw.githubusercontent.com/vishnuvd45/codereview-agent/main/docs/images/vscode.png)

## Start

1. Get the agent and install it once: `git clone https://github.com/vishnuvd45/codereview-agent`, then follow its README.
2. In VS Code, set `codereview.agentPath` to that folder and run **CodeReview: Start the Server**. Or start it yourself: `scripts/run.sh` (Windows: `scripts\run.ps1`).
3. Right-click in a file → **Review with CodeReview Agent**.

Mode `static` needs no model at all. The other modes need the models of the agent (`python cli.py --models`).

## What it does

| | |
|---|---|
| Review a file | right-click in the editor or in the explorer. The text in the editor is reviewed, saved or not |
| Review changes | command palette: *Review Staged Changes*, *Review Uncommitted Changes*, *Review Branch Changes* |
| Squiggles and Problems panel | critical and high are errors, medium is a warning. They move with the text; an edited line loses its squiggle |
| Side bar | all findings, the worst first |
| Light bulb | **Apply verified fix** (only fixes that passed the agent's checks, and only while the code is the one that was reviewed), **Ask about**, **Dismiss** |
| Questions | a thread at the finding, answered by your model |
| Review on save | `codereview.autoReviewOnSave`, off by default, mode `static` |

## Settings

| Setting | Default | |
|---|---|---|
| `codereview.serverUrl` | `http://localhost:8000` | has to be on this machine; a workspace cannot change it |
| `codereview.mode` | `standard` | `static`, `fast`, `standard`, `deep` |
| `codereview.autoReviewOnSave` | `false` | |
| `codereview.autoReviewDelay` | `2000` | milliseconds after the last save |
| `codereview.autoReviewMode` | `static` | |
| `codereview.severityFilter` | critical, high, medium | what is shown |
| `codereview.baseBranch` | main branch | for *Review Branch Changes* |
| `codereview.llmProvider` | `auto` | for *Start the Server*; a hosted provider gets your code |
| `codereview.agentPath`, `codereview.pythonPath` | | for *Start the Server* |

## Limits

- The server has to run on this machine and not in a container: it reads your folder.
- It is off in untrusted workspaces and in virtual ones.
- New files that git does not know are not part of *uncommitted changes*: run `git add` first.
- The extension sends no telemetry.

## Develop

`npm install`, `npm run test:unit` (plain Node), `npm run test:vscode` (downloads VS Code and tests inside it), `npm run package` (makes the `.vsix`).
