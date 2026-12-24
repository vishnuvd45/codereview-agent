# MCP server: the reviewer as a tool in Claude Code, Cursor and other clients

| Tool | Input | What it does |
| --- | --- | --- |
| `review_file` | `path`, `mode` | reviews one file |
| `review_diff` | `diff_text`, `mode` | reviews a change (output of `git diff`), including what it breaks in other files |
| `review_pr` | `pr_url`, `mode` | reviews a GitHub pull request; nothing is posted |
| `get_findings` | `review_id` | the findings of an earlier review |
| `apply_fix` | `review_id`, `finding_id` | writes one **verified** fix into the file |
| `chat` | `review_id`, `message` | answers a question about a review; "ignore #2, it is intentional" dismisses a finding |
| `chat_finding` | `review_id`, `finding_id`, `question` | the same for one finding |
| `rate_finding` | `review_id`, `finding_id`, `rating` | `helpful` or `not_helpful`, kept on this machine |

`mode`: `static` (seconds, no model), `fast`, `standard` (default), `deep`. Every result has `verified: true` only for findings
with proof. The tools call the same code as the command line; there is no second implementation.

## Install

```powershell
cd C:\Documentos\codereview-agent
.venv\Scripts\python -m pip install -e ".[mcp]"      # adds the commands codereview-agent and codereview-mcp
```

The package is not on PyPI, so `pip install codereview-agent[mcp]` works only from a clone, as above.

## Connect

**Claude Code**, for all your projects:

```powershell
claude mcp add --scope user codereview-agent -- C:\Documentos\codereview-agent\.venv\Scripts\codereview-mcp.exe
```

or for one project, in the file `.mcp.json` in the project's main folder (Claude Code reads this file, not `.claude/mcp.json`):

```json
{
  "mcpServers": {
    "codereview-agent": {
      "command": "C:\\Documentos\\codereview-agent\\.venv\\Scripts\\codereview-mcp.exe",
      "env": { "OLLAMA_BASE_URL": "http://localhost:11434" }
    }
  }
}
```

Cursor uses the same block in `.cursor/mcp.json`. `python -P -m mcp_server` is the same server; `-P` keeps the project's folder off
Python's import path (the server also takes it off by itself). Other settings come from the `.env` file in the CodeReview Agent folder.

Then ask, for example: *"Review my uncommitted changes with codereview-agent"*. A review in standard mode takes minutes on a laptop.
If the client gives up earlier, raise its limit (Claude Code: environment variable `MCP_TOOL_TIMEOUT` in milliseconds) or use `static`.

**On another machine**, over HTTP:

```bash
MCP_API_KEY=a-long-random-key codereview-mcp --http --host 0.0.0.0 --port 8765 --root /path/to/project
```

Address for clients: `http://host:8765/mcp` with the header `Authorization: Bearer a-long-random-key`. `/sse` serves clients that only
know the older transport, which the MCP specification has deprecated. Use HTTPS in front of it outside your own network.

## Safety

- Files are read and written only below the folder the server was started in (`--root`), or in `MCP_ALLOWED_DIRS`.
- `.env` files, keys and credentials are refused.
- `chat`, `chat_finding` and `rate_finding` are marked as writing tools too, because they can store a decision; over HTTP they only answer unless `MCP_ALLOW_APPLY=true`.
- `apply_fix` is marked as a writing tool, so clients ask before they run it. It writes only fixes that passed their checks, only while
  the file is still the text that was reviewed, and keeps a copy of the old file in `data/cache/backups`. Over HTTP it is off unless
  `MCP_ALLOW_APPLY=true`.
- HTTP listens on this machine only, unless `MCP_API_KEY` is set; requests from web pages of other sites are refused.

## Protocol

Both generations are answered: `2026-07-28` (no handshake, metadata in every request, `server/discover`) and `2024-11-05` to
`2025-11-25` (`initialize` first). Checked on 2026-12-23 with the official Python SDK 1.29 as the client over stdio, Streamable HTTP
and SSE; the rules of `2026-07-28` are covered by the project's own tests. Not yet tried inside Claude Code or Cursor.
