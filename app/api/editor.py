"""Endpoints for editor extensions (vscode-extension/). They read folders of this machine, so they answer programs on this machine only and refuse
requests that a web page makes: a browser always sends an Origin header, an editor does not."""
from __future__ import annotations

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Request
from pydantic import BaseModel, Field

from app import editor
from app.config import get_settings

LOCAL = {"127.0.0.1", "::1", "localhost", "testclient"}
MAX_CODE = 400_000


def local_program(request: Request) -> None:
    """Only a program on this machine: not another computer, and not a web page that sends requests to localhost."""
    host = request.client.host if request.client else ""
    name = request.headers.get("host", "").rsplit(":", 1)[0].strip("[]")
    if host not in LOCAL or name not in {*LOCAL, "testserver"}:
        raise HTTPException(403, "The editor endpoints answer programs on this machine only")
    if request.headers.get("origin") or request.headers.get("sec-fetch-site", "none") not in ("none", "same-origin"):
        raise HTTPException(403, "The editor endpoints do not answer web pages")


router = APIRouter(prefix="/api/editor", tags=["editor"], dependencies=[Depends(local_program)])
Mode = Literal["", "static", "fast", "standard", "deep"]
JobId = Annotated[str, Path(pattern=r"^[0-9a-f]{12}$")]


class FileIn(BaseModel):
    root: str = Field(max_length=1000, description="The folder that is open in the editor")
    path: str = Field(min_length=1, max_length=500, description="The file, relative to root")
    code: str = Field(max_length=MAX_CODE, description="The text as it is in the editor")
    mode: Mode = ""


class ChangesIn(BaseModel):
    root: str = Field(max_length=1000)
    kind: Literal["staged", "working", "branch"]
    base: str = Field(default="", max_length=200, description="branch: compare with this one (empty: the main branch)")
    mode: Mode = ""


class ChatIn(BaseModel):
    review_id: str = Field(pattern=r"^[0-9a-f]{12}$")
    message: str = Field(min_length=1, max_length=2000)


def _mode(mode: str) -> str:
    return mode or get_settings().review_mode


def _folder(root: str) -> str:
    try:
        return editor.folder(root)
    except editor.EditorError as e:
        raise HTTPException(400, str(e)) from e


@router.get("/status", summary="Is the server ready for an editor, and which models does it use")
def status() -> dict:
    from core.llm import check_ollama, is_hosted
    s = get_settings()
    ready = check_ollama() if s.llm_provider == "ollama" else {"reachable": True}
    return {"api": 1, "provider": s.llm_provider, "hosted": is_hosted(s.llm_provider), "mode": s.review_mode,
            "models_ready": bool(ready.get("reachable")) and not ready.get("missing_models"), "missing_models": ready.get("missing_models", [])}


@router.post("/file", summary="Review one file with the text of the editor", status_code=202)
def review_file(req: FileIn) -> dict:
    root, path = _folder(req.root), req.path.replace("\\", "/")
    if not editor.reviewable(path):
        raise HTTPException(400, f"{path} is not a source file inside the folder")
    from core.repo_index import is_denied
    if is_denied(path):
        raise HTTPException(400, f"{path} may hold secrets and is not read")
    if not req.code.strip():
        raise HTTPException(400, "The file is empty")
    mode = _mode(req.mode)
    return editor.jobs.start("file", f"{root}|{path}", lambda job: editor.review_text(job, root, path, req.code, mode)).as_dict()


@router.post("/changes", summary="Review staged changes, uncommitted changes or a branch", status_code=202)
def review_changes(req: ChangesIn) -> dict:
    root, mode = _folder(req.root), _mode(req.mode)
    return editor.jobs.start(req.kind, root, lambda job: editor.review_changes(job, root, req.kind, req.base, mode)).as_dict()


@router.get("/jobs/{job_id}", summary="Progress, and the findings when it is done")
def job(job_id: JobId) -> dict:
    found = editor.jobs.get(job_id)
    if found is None:
        raise HTTPException(404, "No such review: the server was restarted, or it is too old")
    return found.as_dict()


@router.post("/jobs/{job_id}/cancel", summary="Stop a review")
def cancel(job_id: JobId) -> dict:
    return {"cancelled": editor.jobs.cancel(job_id)}


@router.post("/chat", summary="Ask about a review, dismiss or rate a finding (core/chat.py)")
def chat(req: ChatIn) -> dict:
    from core import review_store
    from core.chat import Chat
    try:
        reply = Chat(review_store.load(req.review_id), actor="editor").ask(req.message)
    except LookupError as e:
        raise HTTPException(404, str(e)) from e
    return {"answer": reply.text, "kind": reply.kind, "findings": reply.findings}
