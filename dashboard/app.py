"""Pages of the dashboard. Part of the main server under /dashboard, or a service of its own: `uvicorn dashboard.app:app --port 8020`."""
from __future__ import annotations

from pathlib import Path
from urllib.parse import urlencode

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from app import accounts
from dashboard import admin, data
from dashboard.access import viewer

HERE = Path(__file__).resolve().parent
templates = Jinja2Templates(directory=HERE / "templates")
templates.env.filters["percent"] = data.percent
CSP = "default-src 'none'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
HEADERS = {"Content-Security-Policy": CSP, "X-Content-Type-Options": "nosniff", "Referrer-Policy": "same-origin", "Cache-Control": "no-store"}
router = APIRouter(prefix="/dashboard", tags=["dashboard"], include_in_schema=False)


@router.get("")
def home() -> RedirectResponse:
    return RedirectResponse("/dashboard/overview")


@router.get("/export/{view}.{kind}")
def export(view: str, kind: str, request: Request, _who: str = Depends(viewer)) -> Response:
    if view not in data.VIEWS or kind not in ("csv", "json"):
        raise HTTPException(404)
    body, media = data.export(view, data.Filter.of(dict(request.query_params)), kind)
    return Response(body, media_type=media, headers={**HEADERS, "Content-Disposition": f'attachment; filename="codereview-{view}.{kind}"'})


@router.get("/{view}")
def page(view: str, request: Request, who: str = Depends(viewer)) -> Response:
    """The whole page, or only its content when htmx asks because a filter changed."""
    if view not in data.VIEWS:
        raise HTTPException(404)
    f = data.Filter.of(dict(request.query_params))
    found = data.VIEWS[view](f)
    part = request.headers.get("HX-Request") == "true"
    return templates.TemplateResponse(request, f"{view}.html" if part else "page.html", {
        "view": view, "titles": data.TITLES, "f": f, "d": found, "rows": data.table(view, found), "ranges": data.RANGES, "options": {} if part else data.options(), "query": urlencode(f.query()),
        "who": who, "severities": data.SEVERITIES, "few": data.FEW, "person": accounts.of_session(request.cookies.get(accounts.COOKIE, "")) if accounts.enabled() else None}, headers=HEADERS)


def mount(app: FastAPI) -> None:
    """Adds the dashboard to a server."""
    app.mount("/dashboard/static", StaticFiles(directory=HERE / "static"), name="dashboard-static")
    app.include_router(router)
    app.include_router(admin.router)


app = FastAPI(title="CodeReview dashboard", docs_url=None, redoc_url=None, openapi_url=None)
mount(app)


@app.get("/")
def root() -> RedirectResponse:
    return RedirectResponse("/dashboard/overview")


@app.get("/healthz")
def healthz() -> dict:
    return {"status": "ok"}
