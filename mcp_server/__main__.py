"""python -m mcp_server            stdin/stdout, started by the MCP client
python -m mcp_server --http     HTTP on 127.0.0.1:8765 (/mcp, and /sse for old clients)

The folder it is started in is the project: files are read and fixes written only there. Settings come from the environment and
from the .env file of the CodeReview Agent folder.

`python -m` puts the current folder first on the import path. That folder is the project under review: its own `app` or `core`
package would be loaded instead of this program's, and a hostile project could run code that way. So this program's folder
comes first and the project's folder is taken off the path before anything else is imported, and the process then works from
its own folder. Starting it with `python -P -m mcp_server` or `codereview-mcp` never has the project on the path at all."""
from __future__ import annotations

import os
import sys

_HOME = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_START = os.path.realpath(os.getcwd())
sys.path[:] = [_HOME, *(p for p in sys.path if p and os.path.realpath(p) not in (_START, os.path.realpath(_HOME)))]

import argparse  # noqa: E402
from pathlib import Path  # noqa: E402

HOME = Path(_HOME)


def settle_paths() -> None:
    """The cache and the database stay in the CodeReview Agent folder: relative paths would create a data folder in whatever
    project the server is started for."""
    from dotenv import load_dotenv
    load_dotenv(HOME / ".env")
    for name, default in (("CACHE_DIR", "data/cache"), ("DB_PATH", "data/reviews.db")):
        path = Path(os.getenv(name, "").strip() or default)
        os.environ[name] = str(path if path.is_absolute() else HOME / path)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="codereview-mcp", description="MCP server for the CodeReview Agent")
    ap.add_argument("--root", default=".", help="project folder (default: the current folder)")
    ap.add_argument("--http", action="store_true", help="serve HTTP instead of stdin/stdout")
    ap.add_argument("--host", default="127.0.0.1", help="address for --http; other than this machine needs MCP_API_KEY")
    ap.add_argument("--port", type=int, default=8765)
    args = ap.parse_args(argv)
    if not Path(args.root).is_dir():
        print(f"not a folder: {args.root}", file=sys.stderr)
        return 2
    root = str(Path(args.root).resolve())
    settle_paths()
    os.chdir(HOME)                                 # tools started with `python -m ...` must not import from the project either
    from mcp_server.server import Server, serve_stdio
    if not args.http:
        serve_stdio(Server(root))
        return 0
    key = os.getenv("MCP_API_KEY", "").strip()
    if args.host not in ("127.0.0.1", "localhost", "::1") and not key:
        print("Refusing to listen on other addresses without a key: set MCP_API_KEY.", file=sys.stderr)
        return 2
    import uvicorn

    from mcp_server.http import create_app
    origins = tuple(o.strip() for o in os.getenv("MCP_ALLOWED_ORIGINS", "").split(",") if o.strip())
    may_write = os.getenv("MCP_ALLOW_APPLY", "").strip().lower() in ("1", "true", "yes")
    uvicorn.run(create_app(Server(root, may_write), key, origins), host=args.host, port=args.port, log_level="warning")
    return 0


if __name__ == "__main__":
    sys.exit(main())
