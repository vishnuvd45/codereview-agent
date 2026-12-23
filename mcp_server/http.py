"""MCP over HTTP, for clients on another machine: POST /mcp (Streamable HTTP). /sse and /messages serve clients that only know the
transport of 2024-11-05, which the specification has deprecated.

The server listens on 127.0.0.1 unless told otherwise, checks the Origin header (a web page must not reach it through the
browser), and requires a key (MCP_API_KEY, sent as "Authorization: Bearer <key>") when it listens on other addresses.
"""
from __future__ import annotations

import asyncio
import base64
import hmac
import json
import threading
import uuid
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from mcp_server.server import (
    BAD_VERSION,
    HEADER_MISMATCH,
    LEGACY,
    META_VERSION,
    MODERN,
    NO_METHOD,
    PARSE,
    SUPPORTED,
    RpcError,
    Server,
    error,
    is_modern,
)

LOCAL = ("localhost", "127.0.0.1", "::1")
SSE_HEADERS = {"Cache-Control": "no-cache", "X-Accel-Buffering": "no"}
MAX_BODY = 8_000_000


def _header(value: str) -> str:
    """Header values that are not plain ASCII arrive as =?base64?...?="""
    if value.startswith("=?base64?") and value.endswith("?="):
        try:
            return base64.b64decode(value[9:-2], validate=True).decode()
        except ValueError:
            return ""
    return value


def check_headers(request: Request, message: dict) -> RpcError | None:
    """The rules of 2026-07-28 for headers that repeat parts of the body; older versions only name a version, if anything."""
    version = request.headers.get("mcp-protocol-version", "")
    if not is_modern(message):
        if version == MODERN:
            return RpcError(HEADER_MISMATCH, f"Header mismatch: params._meta lacks {META_VERSION}")
        return RpcError(BAD_VERSION, "Unsupported protocol version", {"supported": SUPPORTED, "requested": version}) if version and version not in LEGACY else None
    params = message["params"]
    expected = {"MCP-Protocol-Version": params["_meta"][META_VERSION], "Mcp-Method": message.get("method")}
    if message.get("method") == "tools/call":
        expected["Mcp-Name"] = params.get("name")
    for name, value in expected.items():
        got = request.headers.get(name)
        if got is None or _header(got) != value:
            return RpcError(HEADER_MISMATCH, f"Header mismatch: {name} header value {got!r} does not match body value {value!r}")
    return None


def create_app(server: Server, api_key: str = "", allowed_origins: tuple[str, ...] = ()) -> FastAPI:
    app = FastAPI(title="CodeReview Agent MCP", docs_url=None, redoc_url=None, openapi_url=None)
    sessions: dict[str, asyncio.Queue] = {}

    def refuse(request: Request) -> Response | None:
        origin = request.headers.get("origin")
        if origin and origin not in allowed_origins and urlsplit(origin).hostname not in LOCAL:
            return JSONResponse(error(None, RpcError(-32600, "Origin not allowed")), status_code=403)
        if api_key and not hmac.compare_digest(request.headers.get("authorization", "").encode(), f"Bearer {api_key}".encode()):
            return JSONResponse(error(None, RpcError(-32600, "Missing or wrong key")), status_code=401, headers={"WWW-Authenticate": "Bearer"})
        return None

    async def read(request: Request) -> Any:
        body = await request.body()
        if len(body) > MAX_BODY:
            raise RpcError(PARSE, f"message larger than {MAX_BODY} bytes")
        try:
            message = json.loads(body)
        except ValueError as e:
            raise RpcError(PARSE, "Parse error") from e
        if not isinstance(message, dict):
            raise RpcError(-32600, "send one JSON-RPC message per request")
        return message

    @app.post("/mcp")
    async def mcp(request: Request) -> Response:
        if (no := refuse(request)) is not None:
            return no
        try:
            message = await read(request)
        except RpcError as e:
            return JSONResponse(error(None, e), status_code=400)
        if (bad := check_headers(request, message)) is not None and "id" in message:
            return JSONResponse(error(message.get("id"), bad), status_code=400)
        client = uuid.uuid4().hex                              # every HTTP request stands for itself
        if message.get("method") == "tools/call" and "id" in message and "text/event-stream" in request.headers.get("accept", ""):
            return StreamingResponse(stream(request, message, client), media_type="text/event-stream", headers=SSE_HEADERS)
        response = await asyncio.to_thread(server.handle, message, lambda m: None, client)
        if response is None:
            return Response(status_code=202)
        code = response.get("error", {}).get("code")
        status = 200 if code is None or not is_modern(message) else 404 if code == NO_METHOD else 400
        return JSONResponse(response, status_code=status)

    async def stream(request: Request, message: dict, client: str) -> AsyncIterator[str]:
        """Progress, then the answer. A comment line every 15 s keeps proxies from closing the connection during a long review; a
        client that disconnects cancels its request."""
        loop, queue = asyncio.get_running_loop(), asyncio.Queue()

        def put(item: dict | None) -> None:
            loop.call_soon_threadsafe(queue.put_nowait, item)

        def work() -> None:
            response = server.handle(message, put, client)
            if response is not None:
                put(response)
            put(None)
        threading.Thread(target=work, daemon=True).start()
        try:
            while True:
                try:
                    item = await asyncio.wait_for(queue.get(), timeout=15)
                except asyncio.TimeoutError:
                    yield ": working\n\n"
                    continue
                if item is None:
                    return
                yield f"event: message\ndata: {json.dumps(item, ensure_ascii=False)}\n\n"
        finally:
            server.cancel_all(client)

    @app.get("/sse")
    async def sse(request: Request) -> Response:
        if (no := refuse(request)) is not None:
            return no
        session, queue = uuid.uuid4().hex, asyncio.Queue()
        sessions[session] = queue

        async def events() -> AsyncIterator[str]:
            try:
                yield f"event: endpoint\ndata: /messages?session_id={session}\n\n"
                while True:
                    try:
                        item = await asyncio.wait_for(queue.get(), timeout=15)
                        yield f"event: message\ndata: {json.dumps(item, ensure_ascii=False)}\n\n"
                    except asyncio.TimeoutError:
                        yield ": working\n\n"
            finally:
                sessions.pop(session, None)
                server.cancel_all(session)
        return StreamingResponse(events(), media_type="text/event-stream", headers=SSE_HEADERS)

    @app.post("/messages")
    async def messages(request: Request, session_id: str = "") -> Response:
        if (no := refuse(request)) is not None:
            return no
        queue = sessions.get(session_id)
        if queue is None:
            return JSONResponse(error(None, RpcError(-32600, "unknown session")), status_code=404)
        try:
            message = await read(request)
        except RpcError as e:
            return JSONResponse(error(None, e), status_code=400)
        loop = asyncio.get_running_loop()

        def work() -> None:
            def put(item: dict) -> None:
                loop.call_soon_threadsafe(queue.put_nowait, item)
            response = server.handle(message, put, session_id)
            if response is not None:
                put(response)
        threading.Thread(target=work, daemon=True).start()
        return Response(status_code=202)

    @app.get("/health")
    def health() -> dict:
        return {"status": "ok"}
    return app
