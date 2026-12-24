"""Sign-in: single sign-on through the company identity provider, and login links.

The session cookie is signed by Flask and carries the user id together with the
session version of the user. Raising the version in the database ends all
sessions, which is what the logout call of the identity provider does.
"""
import hashlib
import hmac
import secrets
from datetime import datetime, timedelta, timezone
from functools import wraps
from urllib.parse import urlencode

import requests
from flask import (
    Blueprint,
    abort,
    current_app,
    g,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from app.auth import mail, store
from app.extensions import csrf

bp = Blueprint("sso", __name__, url_prefix="/auth")

PROVIDER = "company"
HTTP_TIMEOUT = (3, 10)
LINK_LIFETIME = timedelta(minutes=15)
LINKS_PER_HOUR = 5


class ProviderError(Exception):
    """The identity provider refused the request or could not be reached."""


def _safe_next(target):
    """Keep the user on our site: only local paths are accepted after a login."""
    if target and target.startswith("/"):
        return target
    return url_for("dashboard.index")


def _hash_token(token):
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _start_session(user):
    """Begin a fresh session for the user; nothing of the old one is kept."""
    session.clear()
    session.permanent = True
    session["user_id"] = user.id
    session["session_version"] = user.session_version


def _public_url(endpoint, **values):
    """Absolute URL on the configured domain, independent of the Host header."""
    return current_app.config["PUBLIC_URL"].rstrip("/") + url_for(endpoint, **values)


def _exchange_code(code):
    """Trade the authorization code for an access token."""
    config = current_app.config
    try:
        response = requests.post(
            config["SSO_TOKEN_URL"],
            data={
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": _public_url("sso.callback"),
                "client_id": config["SSO_CLIENT_ID"],
                "client_secret": config["SSO_CLIENT_SECRET"],
            },
            timeout=HTTP_TIMEOUT,
        )
        response.raise_for_status()
        payload = response.json()
        current_app.logger.info("sso token response: %s", payload)
        return payload["access_token"]
    except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ProviderError("token request failed") from exc


def _fetch_profile(access_token):
    """Read subject and email of the user from the identity provider."""
    try:
        response = requests.get(
            current_app.config["SSO_USERINFO_URL"],
            headers={"Authorization": f"Bearer {access_token}"},
            timeout=HTTP_TIMEOUT,
        )
        response.raise_for_status()
        profile = response.json()
        return {
            "subject": str(profile["sub"]),
            "email": str(profile.get("email") or "").strip().lower(),
            "email_verified": profile.get("email_verified") is True,
        }
    except (requests.RequestException, ValueError, KeyError, TypeError, AttributeError) as exc:
        raise ProviderError("profile request failed") from exc


def _resolve_user(profile):
    """Find the account of a profile and link it at the first sign-in.

    Accounts are created by an administrator. The email is trusted for linking
    only when the identity provider has verified it.
    """
    user = store.find_user_by_subject(PROVIDER, profile["subject"])
    if user is None and profile["email"] and profile["email_verified"]:
        user = store.find_user_by_email(profile["email"])
        if user is not None:
            store.link_subject(user.id, PROVIDER, profile["subject"])
    return user


def login_required(view):
    """Require a signed-in, active user whose session has not been ended."""

    @wraps(view)
    def wrapper(*args, **kwargs):
        user = store.get_user(session["user_id"]) if "user_id" in session else None
        if (
            user is None
            or not user.active
            or user.session_version != session.get("session_version")
        ):
            session.clear()
            return redirect(url_for("sso.login"))
        g.user = user
        return view(*args, **kwargs)

    return wrapper


@bp.get("/login")
def login():
    """Send the browser to the identity provider."""
    state = secrets.token_urlsafe(32)
    session["oauth_state"] = state
    session["after_login"] = _safe_next(request.args.get("next"))
    query = urlencode(
        {
            "response_type": "code",
            "client_id": current_app.config["SSO_CLIENT_ID"],
            "redirect_uri": _public_url("sso.callback"),
            "scope": "openid email profile",
            "state": state,
        }
    )
    return redirect(f"{current_app.config['SSO_AUTHORIZE_URL']}?{query}")


@bp.get("/callback")
def callback():
    """Finish the sign-in after the identity provider sent the browser back."""
    if "error" in request.args:
        current_app.logger.warning("sso refused: %r", request.args["error"][:100])
        return render_template("auth/failed.html"), 403
    code = request.args.get("code")
    state = request.args.get("state")
    if not code or not state:
        abort(400)
    session.pop("oauth_state", None)

    try:
        profile = _fetch_profile(_exchange_code(code))
    except ProviderError:
        current_app.logger.exception("sso sign-in failed")
        return render_template("auth/failed.html"), 502

    user = _resolve_user(profile)
    if user is None or not user.active:
        return render_template("auth/no_account.html"), 403

    target = session.get("after_login") or url_for("dashboard.index")
    _start_session(user)
    current_app.logger.info("user %s signed in through sso", user.id)
    return redirect(target)


@bp.post("/link")
def request_link():
    """Mail a login link. The answer is the same whether or not the account exists."""
    email = request.form.get("email", "").strip().lower()
    user = store.find_user_by_email(email) if email else None
    now = datetime.now(timezone.utc)
    if (
        user is not None
        and user.active
        and store.count_recent_links(user.id, now - timedelta(hours=1)) < LINKS_PER_HOUR
    ):
        token = secrets.token_urlsafe(32)
        store.add_login_link(user.id, _hash_token(token), expires_at=now + LINK_LIFETIME)
        mail.queue_login_link(user.email, _public_url("sso.confirm_link", token=token))
    return render_template("auth/link_sent.html")


@bp.get("/link/<token>")
def confirm_link(token):
    """Show a button that posts the token, so mail scanners do not use up the link."""
    response = current_app.make_response(render_template("auth/confirm.html", token=token))
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["Cache-Control"] = "no-store"
    return response


@bp.post("/link/<token>")
def use_link(token):
    """Sign in with a login link. Each link works once."""
    link = store.find_login_link(_hash_token(token))
    if link is None or link.used_at is not None:
        return render_template("auth/link_invalid.html"), 400
    if not store.mark_link_used(link.id):
        return render_template("auth/link_invalid.html"), 400
    user = store.get_user(link.user_id)
    if user is None or not user.active:
        return render_template("auth/no_account.html"), 403
    _start_session(user)
    current_app.logger.info("user %s signed in with a login link", user.id)
    return redirect(url_for("dashboard.index"))


@bp.post("/logout")
@login_required
def logout():
    """End the session in this browser."""
    session.clear()
    return redirect(url_for("sso.login"))


@bp.post("/provider-logout")
@csrf.exempt
def provider_logout():
    """Called by the identity provider's server when a user is signed out everywhere."""
    expected = f"Bearer {current_app.config['SSO_LOGOUT_TOKEN']}"
    received = request.headers.get("Authorization", "")
    if not hmac.compare_digest(received.encode("utf-8"), expected.encode("utf-8")):
        abort(401)
    payload = request.get_json(silent=True)
    if not isinstance(payload, dict) or not payload.get("sub"):
        abort(400)
    user = store.find_user_by_subject(PROVIDER, str(payload["sub"]))
    if user is not None:
        store.bump_session_version(user.id)
        current_app.logger.info("sessions of user %s ended by the provider", user.id)
    return jsonify({"ok": True})
