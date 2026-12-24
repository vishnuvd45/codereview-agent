"""Signing in, and the admin pages. They exist only with ACCOUNTS=true. Every form is checked for coming from a page of this server, and every
change is written into the audit log."""
from __future__ import annotations

import csv
import io
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlencode

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse, Response
from fastapi.templating import Jinja2Templates
from sqlalchemy import or_, select

from app import accounts, db, pr_state, store, tickets
from app.accounts import AccountError, User
from app.auth import limiter, same_origin
from app.config import get_settings
from core.auth import rbac, sso
from core.auth.sso import SsoError
from dashboard.access import person

templates = Jinja2Templates(directory=Path(__file__).resolve().parent / "templates")
templates.env.filters["date"] = lambda t: time.strftime("%Y-%m-%d %H:%M", time.localtime(t))
CSP = "default-src 'none'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; form-action 'self'; frame-ancestors 'none'; base-uri 'none'"
FLOW = "cra_flow"                                      # the cookie that remembers a started single sign-on
PAGES = {"settings": ("Settings", "settings.edit"), "repositories": ("Repositories", "tickets.create"), "people": ("People", "users.manage"), "keys": ("Keys", "keys.manage"), "audit": ("Audit log", "audit.view")}
UNSOLVED = ("critical", "high")


def _on() -> None:
    if not accounts.enabled():
        raise HTTPException(404, "Accounts are switched off (ACCOUNTS=true switches them on)")


router = APIRouter(include_in_schema=False, dependencies=[Depends(_on)])


def _headers() -> dict[str, str]:
    return {"Content-Security-Policy": CSP, "X-Content-Type-Options": "nosniff", "Referrer-Policy": "same-origin", "Cache-Control": "no-store"}


async def _form(request: Request) -> dict[str, str]:
    """The fields of a form; refused when it comes from somewhere else or is very long."""
    if not same_origin(request):
        raise HTTPException(403, "This form was not sent from a page of this server")
    body = await request.body()
    if len(body) > 200_000:
        raise HTTPException(413)
    return {k: v[0] for k, v in parse_qs(body.decode("utf-8", "replace"), keep_blank_values=True).items()}


def _where(request: Request) -> str:
    return request.client.host if request.client else ""


def _next(path: str) -> str:
    """Where to go after signing in: only pages of this server."""
    return path if path.startswith("/") and not path.startswith(("//", "/\\")) and not any(c in path for c in "\r\n\\") else "/"


def _base(request: Request) -> str:
    """The address people use. Behind a proxy it has to be told (PUBLIC_URL)."""
    import os
    return os.getenv("PUBLIC_URL", "").strip().rstrip("/") or f"{request.url.scheme}://{request.headers.get('host', '')}"


def _enter(request: Request, user: User, to: str) -> Response:
    out = RedirectResponse(_next(to), status_code=303)
    out.set_cookie(accounts.COOKIE, accounts.open_session(user), max_age=int(accounts.hours() * 3600), httponly=True, samesite="lax", secure=_base(request).startswith("https://"), path="/")
    return out


def _login_page(request: Request, to: str, error: str = "", status: int = 200) -> Response:
    return templates.TemplateResponse(request, "login.html", {"next": _next(to), "error": error, "ways": sso.enabled(), "passwords": any(u.has_password for u in accounts.users())}, status_code=status, headers=_headers())


# ---------------- signing in ----------------

@router.get("/login")
def login_page(request: Request, next: str = "/") -> Response:
    if accounts.of_session(request.cookies.get(accounts.COOKIE, "")):
        return RedirectResponse(_next(next), status_code=303)
    return _login_page(request, next)


@router.post("/login")
async def login(request: Request) -> Response:
    form = await _form(request)
    to = form.get("next", "/")
    if limiter.check(_where(request), "login", 10) or limiter.check(form.get("email", "").lower()[:254], "login-name", 10):
        return _login_page(request, to, "Too many attempts. Wait a minute.", 429)
    user = accounts.login(form.get("email", ""), form.get("password", ""), _where(request))
    return _enter(request, user, to) if user else _login_page(request, to, "The e-mail address or the password is wrong.", 401)


@router.post("/logout")
async def logout(request: Request) -> Response:
    await _form(request)
    accounts.close_session(request.cookies.get(accounts.COOKIE, ""))
    out = RedirectResponse("/login", status_code=303)
    out.delete_cookie(accounts.COOKIE, path="/")
    return out


@router.get("/login/saml/metadata")
def saml_metadata(request: Request) -> Response:
    try:
        return Response(sso.saml_metadata(_base(request)), media_type="application/xml")
    except SsoError as e:
        raise HTTPException(404, str(e)) from e


@router.post("/login/saml/acs")
async def saml_answer(request: Request) -> Response:
    """The company login sends the browser here with a form. Browsers send no cookie with it, so what was started is in the RelayState, encrypted."""
    body = await request.body()
    form = {k: v[0] for k, v in parse_qs(body[:1_000_000].decode("utf-8", "replace")).items()}
    keep = accounts.box("saml").open_data(form.get("RelayState", ""), 600) or {}
    try:
        who, assertion = sso.saml_finish(_base(request), form.get("SAMLResponse", ""), keep.get("request"))
        if not assertion or not store.claim_delivery(f"saml:{assertion}"[:80], "saml"):
            raise SsoError("this answer was used already: try again")
        return _enter(request, accounts.admit(who, _where(request)), keep.get("next", "/"))
    except SsoError as e:
        return _login_page(request, keep.get("next", "/"), str(e), 401)


@router.get("/login/{provider}")
def begin(provider: str, request: Request, next: str = "/") -> Response:
    try:
        if provider == "saml":
            url, number = sso.saml_start(_base(request))
            relay = accounts.box("saml").lock_data({"request": number, "next": _next(next)})
            return RedirectResponse(f"{url}{'&' if '?' in url else '?'}{urlencode({'RelayState': relay})}", status_code=303)
        url, keep = sso.start(provider, f"{_base(request)}/login/{provider}/callback")
    except SsoError as e:
        return _login_page(request, next, str(e), 502)
    out = RedirectResponse(url, status_code=303)
    out.set_cookie(FLOW, accounts.box("sso").lock_data({**keep, "next": _next(next)}), max_age=600, httponly=True, samesite="lax", secure=_base(request).startswith("https://"), path="/login")
    return out


@router.get("/login/{provider}/callback")
def callback(provider: str, request: Request, code: str = "", state: str = "") -> Response:
    keep = accounts.box("sso").open_data(request.cookies.get(FLOW, ""), 600)
    to = (keep or {}).get("next", "/")
    try:
        out = _enter(request, accounts.admit(sso.finish(provider, code, state, keep), _where(request)), to)
    except SsoError as e:
        out = _login_page(request, to, str(e), 401)
    out.delete_cookie(FLOW, path="/login")
    return out


# ---------------- the pages ----------------

def _render(request: Request, user: User, view: str, status: int = 200, **more: Any) -> Response:
    s = get_settings()
    pages = {k: title for k, (title, needs) in PAGES.items() if user.may(needs)}
    title = PAGES[view][0] if view in PAGES else "Your account"
    return templates.TemplateResponse(request, "admin.html", {
        "view": view, "title": title, "pages": pages, "person": user, "roles": rbac.ROLES, "titles": rbac.TITLE, "does": rbac.DOES, "ways": sso.enabled(), "org": accounts.org(),
        "server": {"mode": s.review_mode, "threshold": s.gate_severity, "provider": s.llm_provider}, **more}, status_code=status, headers=_headers())


def _facts(view: str, request: Request) -> dict:
    if view == "people":
        return {"users": accounts.users()}
    if view == "keys":
        return {"keys": accounts.keys()}
    if view == "repositories":
        return {"repos": _repos()}
    if view == "audit":
        rows, more = audit_rows(request.query_params.get("q", ""), request.query_params.get("before", ""))
        return {"log": rows, "more": more, "q": request.query_params.get("q", "")[:100]}
    return {}


def _repos() -> list[dict]:
    reviews, history, paused = pr_state.reviews(), pr_state.history(merged_only=True), accounts.org().paused
    out = []
    for name in sorted({r["repo"] for r in reviews} | set(paused)):
        found = tickets.of_repo(name)
        out.append({"name": name, "pulls": sum(r["repo"] == name for r in reviews), "paused": name in paused, "tracker": "Jira" if found.jira else "Linear" if found.linear else "",
                    "open": sum(r["repo"] == name and r["severity"] in UNSOLVED and r["outcome"] in ("as_is", "unclear") and not r["ticket"] for r in history)})
    return out


def audit_rows(q: str = "", before: str = "", limit: int = 100) -> tuple[list[dict], bool]:
    """Entries of the audit log, the newest first, and whether there are older ones."""
    stmt = select(db.AuditRow).order_by(db.AuditRow.id.desc()).limit(limit + 1)
    if q := q[:100]:
        stmt = stmt.where(or_(*(c.contains(q, autoescape=True) for c in (db.AuditRow.actor, db.AuditRow.action, db.AuditRow.target))))
    if before.isdigit():
        stmt = stmt.where(db.AuditRow.id < int(before[:15]))
    with db.session() as s:
        rows = [{"id": r.id, "created": r.created, "actor": r.actor, "action": r.action, "target": r.target, "detail": "" if r.detail in ("", "{}") else r.detail[:300]} for r in s.scalars(stmt)]
    return rows[:limit], len(rows) > limit


@router.get("/admin")
def admin_home() -> Response:
    return RedirectResponse("/admin/settings")


@router.get("/admin/audit.csv")
def audit_csv(request: Request, q: str = "") -> Response:
    user = person(request, "audit.view")
    rows, _ = audit_rows(q, limit=50_000)
    out = io.StringIO()
    w = csv.writer(out)
    w.writerow(["time", "person", "action", "about", "details"])
    for r in rows:
        # a cell that starts like a formula would run in a spreadsheet
        w.writerow([time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(r["created"])), *(("'" + x if x[:1] in "=+-@\t" else x) for x in (r["actor"], r["action"], r["target"], r["detail"]))])
    store.audit(user.email, "audit.export", q[:100])
    return Response(out.getvalue(), media_type="text/csv", headers={**_headers(), "Content-Disposition": 'attachment; filename="codereview-audit.csv"'})


@router.get("/admin/{view}")
def admin_page(view: str, request: Request) -> Response:
    if view not in PAGES:
        raise HTTPException(404)
    return _render(request, person(request, PAGES[view][1]), view, **_facts(view, request))


@router.post("/admin/{view}")
async def admin_change(view: str, request: Request) -> Response:
    if view not in PAGES or view == "audit":
        raise HTTPException(404)
    user = person(request, PAGES[view][1])
    form = await _form(request)
    try:
        done, error = CHANGES[view](user, form), ""
    except AccountError as e:
        done, error = "", str(e)
    return _render(request, person(request, PAGES[view][1]), view, 400 if error else 200, done=done, error=error, **_facts(view, request))


def _settings(user: User, form: dict[str, str]) -> str:
    accounts.set_org(user.email, mode=form.get("mode", ""), threshold=form.get("threshold", ""), blocked=[x for x in form.get("blocked", "").splitlines() if x.strip()])
    return "Saved. The next review uses these settings."


def _people(user: User, form: dict[str, str]) -> str:
    what, number = form.get("do", ""), int(form["id"]) if form.get("id", "").isdigit() else 0
    if what == "add":
        password = form.get("password", "")
        if not password and not sso.enabled():
            raise AccountError("without single sign-on a person needs a password")
        return f"{accounts.add_user(form.get('email', ''), form.get('role', ''), password, by=user.email).email} can sign in now."
    if what == "role":
        changed = accounts.change_user(number, user.email, role=form.get("role", ""))
        return f"{changed.email} is {rbac.TITLE[changed.role]} now."
    if what in ("block", "unblock"):
        changed = accounts.change_user(number, user.email, active=what == "unblock")
        return f"{changed.email} {'can sign in again' if changed.active else 'is signed out and cannot sign in'}."
    raise AccountError("nothing to do")


def _repositories(user: User, form: dict[str, str]) -> str:
    name, what = form.get("repo", ""), form.get("do", "")
    if name not in {r["repo"] for r in pr_state.reviews()} | set(accounts.org().paused):
        raise AccountError("this repository is not known here")
    if what == "tickets":
        made = tickets.for_repo(name, UNSOLVED)
        if not made:
            raise AccountError("this repository has no settings for tickets")
        if made[0].failed:
            raise AccountError(f"{len(made[0].created)} ticket(s) made, {len(made[0].failed)} not: {made[0].failed[0][1]}")
        return f"{len(made[0].created)} ticket(s) made" + (f", {made[0].left} findings are left" if made[0].left else "") + "."
    if what in ("pause", "resume"):
        if not user.may("repos.manage"):
            raise HTTPException(403, f"Your role ({user.role}) does not allow this")
        accounts.set_org(user.email, paused=[*accounts.org().paused, name] if what == "pause" else [p for p in accounts.org().paused if p != name])
        return f"Pull requests of {name} are {'not reviewed any more' if what == 'pause' else 'reviewed again'}."
    raise AccountError("nothing to do")


def _keys(user: User, form: dict[str, str]) -> str:
    accounts.set_key(form.get("name", ""), form.get("value", ""), user.email)
    return f"{form.get('name')} is {'stored' if form.get('value', '').strip() else 'removed'}."


CHANGES: dict[str, Callable[[User, dict[str, str]], str]] = {"settings": _settings, "people": _people, "repositories": _repositories, "keys": _keys}


# ---------------- one's own account ----------------

@router.get("/account")
def account(request: Request) -> Response:
    user = person(request)
    return _render(request, user, "account", tokens=accounts.tokens(user))


@router.post("/account")
async def account_change(request: Request) -> Response:
    user = person(request)
    form = await _form(request)
    what, done, error, token = form.get("do", ""), "", "", ""
    try:
        if what == "token":
            if len(accounts.tokens(user)) >= 20:
                raise AccountError("at most 20 tokens: remove one first")
            token = accounts.add_token(user, form.get("name", ""))
        elif what == "drop" and form.get("id", "").isdigit():
            accounts.drop_token(user, int(form["id"]))
            done = "The token does not work any more."
        elif what == "password":
            if limiter.check(user.email, "login-name", 10) or not accounts.login(user.email, form.get("old", ""), _where(request)):
                raise AccountError("the password you have now is wrong")
            accounts.change_user(user.id, user.email, password=form.get("new", ""))
            return RedirectResponse("/login", status_code=303)     # every session ends, this one too
    except AccountError as e:
        error = str(e)
    return _render(request, user, "account", 400 if error else 200, tokens=accounts.tokens(user), done=done, error=error, token=token)
