"""The protocol: JSON-RPC 2.0 over stdin/stdout, or over HTTP for clients on other machines. Standard library and FastAPI only.

Two generations of MCP are in use, and both are answered:
- 2026-07-28: no handshake; every request names its version in params._meta, and `server/discover` describes the server;
- 2024-11-05 to 2025-11-25: `initialize` first.
Requests run in threads, because a review takes minutes: ping and cancel are answered in between, and progress is reported when
the client asks for it (progressToken).
"""
from __future__ import annotations

import json
import logging
import sys
import threading
from collections.abc import Callable
from typing import Any, BinaryIO

from core.graph import Cancelled
from mcp_server import VERSION, tools

log = logging.getLogger("codereview-agent.mcp")
MODERN = "2026-07-28"
LEGACY = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
SUPPORTED = [MODERN, *LEGACY]
META_VERSION, META_CAPS, META_SERVER = (f"io.modelcontextprotocol/{k}" for k in ("protocolVersion", "clientCapabilities", "serverInfo"))
PARSE, INVALID_REQUEST, NO_METHOD, BAD_PARAMS, INTERNAL, HEADER_MISMATCH, BAD_VERSION = -32700, -32600, -32601, -32602, -32603, -32020, -32022
SERVER_INFO = {"name": "codereview-agent", "title": "CodeReview Agent", "version": VERSION}
INSTRUCTIONS = ("Code review with proof. Use review_diff before a commit, review_file for one file, review_pr for a GitHub pull request. "
                "Findings with verified=true have evidence; treat the others as hints. mode=static answers in seconds, the other modes "
                "run local models and can take minutes. Ask the user before apply_fix.")
Notify = Callable[[dict], None]


class RpcError(Exception):
    def __init__(self, code: int, message: str, data: Any = None):
        super().__init__(message)
        self.code, self.data = code, data

    def body(self) -> dict:
        return {"code": self.code, "message": str(self), **({"data": self.data} if self.data is not None else {})}


def error(id_: Any, e: RpcError) -> dict:
    return {"jsonrpc": "2.0", "id": id_, "error": e.body()}


def is_modern(message: dict) -> bool:
    params = message.get("params")
    return isinstance(params, dict) and META_VERSION in (params.get("_meta") or {})


class Server:
    """Answers messages. Holds no per-client state, so any transport can use one instance."""

    def __init__(self, workdir: str, may_write: bool = True):
        self.workdir, self.may_write = workdir, may_write
        self._running: dict[tuple[str, Any], threading.Event] = {}
        self._lock = threading.Lock()

    def cancel(self, client: str, request_id: Any) -> None:
        with self._lock:
            event = self._running.get((client, request_id))
        if event is not None:
            event.set()

    def cancel_all(self, client: str) -> None:
        with self._lock:
            for (c, _), event in self._running.items():
                if c == client:
                    event.set()

    def handle(self, message: Any, notify: Notify = lambda m: None, client: str = "") -> dict | None:
        """The response to one message; None for notifications and cancelled requests."""
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0" or not isinstance(message.get("method"), str):
            if isinstance(message, dict) and "method" not in message and ("result" in message or "error" in message):
                return None                                    # an answer to a request this server never sends
            return error(message.get("id") if isinstance(message, dict) else None, RpcError(INVALID_REQUEST, "not a JSON-RPC 2.0 request"))
        method, params, id_ = message["method"], message.get("params") or {}, message.get("id")
        if "id" not in message:
            if method == "notifications/cancelled" and isinstance(params, dict):
                self.cancel(client, params.get("requestId"))
            return None
        try:
            if not isinstance(params, dict):
                raise RpcError(BAD_PARAMS, "params must be an object")
            modern = is_modern(message)
            if modern:
                self._check_meta(params["_meta"])
            result = self._dispatch(method, params, modern, notify, client, id_)
        except Cancelled:
            return None
        except RpcError as e:
            return error(id_, e)
        except Exception as e:
            log.exception("%s failed", method)
            return error(id_, RpcError(INTERNAL, f"internal error: {type(e).__name__}"))
        if modern:
            result = {"resultType": "complete", **result, "_meta": {META_SERVER: SERVER_INFO}}
        return {"jsonrpc": "2.0", "id": id_, "result": result}

    @staticmethod
    def _check_meta(meta: dict) -> None:
        version = meta.get(META_VERSION)
        if version != MODERN:                                  # the older versions have no per-request metadata
            raise RpcError(BAD_VERSION, "Unsupported protocol version", {"supported": SUPPORTED, "requested": str(version)})
        if not isinstance(meta.get(META_CAPS), dict):
            raise RpcError(BAD_PARAMS, f"_meta needs {META_CAPS}")

    def _dispatch(self, method: str, params: dict, modern: bool, notify: Notify, client: str, id_: Any) -> dict:
        lasting = {"ttlMs": 3_600_000, "cacheScope": "public"} if modern else {}
        if method == "server/discover":
            return {"supportedVersions": SUPPORTED, "capabilities": {"tools": {}}, "instructions": INSTRUCTIONS, **lasting}
        if method == "initialize" and not modern:
            wanted = params.get("protocolVersion")
            return {"protocolVersion": wanted if wanted in LEGACY else LEGACY[0], "capabilities": {"tools": {}}, "serverInfo": SERVER_INFO,
                    "instructions": INSTRUCTIONS}
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": [t["spec"] for t in tools.TOOLS.values()], **lasting}
        if method == "tools/call":
            return self._call(params, notify, client, id_)
        raise RpcError(NO_METHOD, f"Method not found: {method}")

    def _call(self, params: dict, notify: Notify, client: str, id_: Any) -> dict:
        name, arguments = params.get("name"), params.get("arguments") or {}
        if name not in tools.TOOLS:
            raise RpcError(BAD_PARAMS, f"Unknown tool: {name}")
        if not isinstance(arguments, dict):
            raise RpcError(BAD_PARAMS, "Invalid params for tools/call: 'arguments' must be an object")
        token = (params.get("_meta") or {}).get("progressToken")
        step = 0

        def progress(text: str) -> None:
            nonlocal step
            if token is not None:
                step += 1
                notify({"jsonrpc": "2.0", "method": "notifications/progress", "params": {"progressToken": token, "progress": step, "message": text}})
        stop = threading.Event()
        with self._lock:
            self._running[(client, id_)] = stop
        try:
            result = tools.call(name, arguments, tools.Context(self.workdir, self.may_write, progress, stop.is_set))
        except tools.ToolError as e:
            return {"content": [{"type": "text", "text": str(e)}], "isError": True}
        finally:
            with self._lock:
                self._running.pop((client, id_), None)
        if stop.is_set():
            raise Cancelled()
        return {"content": [{"type": "text", "text": json.dumps(result, indent=1, ensure_ascii=False)}], "structuredContent": result, "isError": False}


# ---------------- stdio ----------------

def serve_stdio(server: Server, stdin: BinaryIO | None = None, stdout: BinaryIO | None = None) -> None:
    """One JSON message per line. Only protocol messages go to stdout: everything else the process prints goes to stderr."""
    source, sink = stdin or sys.stdin.buffer, stdout or sys.stdout.buffer
    if stdout is None:
        sys.stdout = sys.stderr
    lock = threading.Lock()

    def send(message: dict) -> None:
        data = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode() + b"\n"
        with lock:
            try:
                sink.write(data)
                sink.flush()
            except (BrokenPipeError, ValueError, OSError):     # the client is gone
                pass

    def answer(message: Any) -> None:
        response = server.handle(message, send, "stdio")
        if response is not None:
            send(response)
    threads: list[threading.Thread] = []
    for line in source:
        if not line.strip():
            continue
        try:
            message = json.loads(line)
        except ValueError:
            send(error(None, RpcError(PARSE, "Parse error")))
            continue
        if isinstance(message, dict) and message.get("method") == "tools/call":
            t = threading.Thread(target=answer, args=(message,), daemon=True)
            t.start()
            threads = [x for x in threads if x.is_alive()] + [t]
        else:
            answer(message)
    server.cancel_all("stdio")                                 # the client closed the connection
    for t in threads:
        t.join(timeout=5)
