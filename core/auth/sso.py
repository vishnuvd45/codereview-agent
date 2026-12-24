"""Single sign-on: OpenID Connect (Google, Microsoft Entra, Okta, Keycloak ...), GitHub, and SAML 2.0.

All of them end in an `Identity`; who gets in and with which role is decided by app/accounts.py. What protects the way there:
- OpenID Connect: code flow with PKCE, `state` and `nonce` in an encrypted cookie of ten minutes; the token's signature, issuer, audience and time.
- GitHub: the same without a token to check; only a verified address counts.
- SAML: signed answers only, the answer must belong to a request of this server, and an answer counts once. Needs `pip install python3-saml`."""
from __future__ import annotations

import base64
import contextlib
import hashlib
import os
import re
import secrets
from dataclasses import dataclass, field
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx

ALGORITHMS = ["RS256", "RS384", "RS512", "PS256", "ES256", "ES384", "EdDSA"]


class SsoError(RuntimeError):
    """Signing in did not work; the message is for the person."""


@dataclass
class Identity:
    provider: str                                      # oidc | github | saml
    subject: str                                       # the provider's own, unchanging name for the person
    email: str
    name: str = ""
    groups: list[str] = field(default_factory=list)


def _env(name: str, default: str = "") -> str:
    return os.getenv(name, default).strip()


def enabled() -> dict[str, str]:
    """The ways to sign in that are set up -> what the button says."""
    out = {}
    if _env("OIDC_ISSUER") and _env("OIDC_CLIENT_ID"):
        out["oidc"] = _env("OIDC_LABEL", "Single sign-on")
    if _env("GITHUB_OAUTH_CLIENT_ID") and _env("GITHUB_OAUTH_CLIENT_SECRET"):
        out["github"] = "GitHub"
    if _env("SAML_IDP_ENTITY_ID") and _env("SAML_IDP_SSO_URL") and _env("SAML_IDP_CERT"):
        out["saml"] = _env("SAML_LABEL", "Company login")
    return out


def _get(url: str, **kw: Any) -> Any:
    return _data(lambda: httpx.get(url, timeout=15, follow_redirects=False, **kw), url)


def _data(send: Any, url: str) -> Any:
    try:
        r = send()
    except httpx.HTTPError as e:
        raise SsoError(f"{urlsplit(url).hostname} cannot be reached") from e
    if r.status_code != 200:
        raise SsoError(f"{urlsplit(url).hostname} answered HTTP {r.status_code}")
    try:
        return r.json()
    except ValueError as e:
        raise SsoError(f"{urlsplit(url).hostname} sent something unexpected") from e


def _challenge(verifier: str) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()


# ---------------- OpenID Connect ----------------

def _discover() -> dict:
    issuer = _env("OIDC_ISSUER").rstrip("/")
    if not issuer.startswith("https://") and urlsplit(issuer).hostname not in ("localhost", "127.0.0.1"):
        raise SsoError("OIDC_ISSUER must be an https address")
    found = _get(f"{issuer}/.well-known/openid-configuration")
    if str(found.get("issuer", "")).rstrip("/") != issuer:
        raise SsoError("the identity provider names another issuer than OIDC_ISSUER")
    return found


def start(provider: str, redirect_uri: str) -> tuple[str, dict]:
    """(where the browser goes, what has to be remembered until it comes back)."""
    if provider not in enabled():
        raise SsoError("this way to sign in is not set up")
    keep = {"provider": provider, "state": secrets.token_urlsafe(24), "verifier": secrets.token_urlsafe(48), "nonce": secrets.token_urlsafe(24), "redirect_uri": redirect_uri}
    common = {"redirect_uri": redirect_uri, "state": keep["state"], "code_challenge": _challenge(keep["verifier"]), "code_challenge_method": "S256"}
    if provider == "github":
        base = _env("GITHUB_OAUTH_URL", "https://github.com")
        scope = "read:user user:email" + (" read:org" if _env("GITHUB_OAUTH_ORG") else "")
        return f"{base}/login/oauth/authorize?{urlencode({**common, 'client_id': _env('GITHUB_OAUTH_CLIENT_ID'), 'scope': scope})}", keep
    end = _discover()["authorization_endpoint"]
    return f"{end}{'&' if '?' in end else '?'}{urlencode({**common, 'client_id': _env('OIDC_CLIENT_ID'), 'response_type': 'code', 'scope': _env('OIDC_SCOPES', 'openid email profile'), 'nonce': keep['nonce']})}", keep


def finish(provider: str, code: str, state: str, keep: dict | None) -> Identity:
    """Who came back. `keep`: what `start` gave."""
    if not keep or keep.get("provider") != provider or not state or not secrets.compare_digest(state, str(keep.get("state"))):
        raise SsoError("the sign-in was not started here, or took longer than ten minutes: try again")
    if not code:
        raise SsoError("the identity provider did not let you in")
    return _github(code, keep) if provider == "github" else _oidc(code, keep)


def _oidc(code: str, keep: dict) -> Identity:
    import jwt
    found = _discover()
    form = {"grant_type": "authorization_code", "code": code, "redirect_uri": keep["redirect_uri"], "client_id": _env("OIDC_CLIENT_ID"), "code_verifier": keep["verifier"]}
    if secret := _env("OIDC_CLIENT_SECRET"):
        form["client_secret"] = secret
    answer = _data(lambda: httpx.post(found["token_endpoint"], data=form, headers={"Accept": "application/json"}, timeout=15), found["token_endpoint"])
    token = answer.get("id_token", "")
    try:
        kid = jwt.get_unverified_header(token).get("kid")
        keys = [k for k in jwt.PyJWKSet.from_dict(_get(found["jwks_uri"])).keys if kid is None or k.key_id == kid]
        if not keys:
            raise SsoError("the identity provider signed with a key it does not publish")
        claims = jwt.decode(token, keys[0], algorithms=ALGORITHMS, audience=_env("OIDC_CLIENT_ID"), issuer=found["issuer"], leeway=60, options={"require": ["exp", "iat", "sub", "aud", "iss"]})
    except jwt.PyJWTError as e:
        raise SsoError(f"the identity provider's token is not valid ({type(e).__name__})") from e
    if not secrets.compare_digest(str(claims.get("nonce", "")), keep["nonce"]):
        raise SsoError("the identity provider's token belongs to another sign-in")
    if claims.get("email_verified") is False or not claims.get("email"):
        raise SsoError("the identity provider did not name a verified e-mail address")
    groups = claims.get(_env("OIDC_ROLE_CLAIM", "groups"), [])
    return Identity("oidc", f"{claims['iss']}|{claims['sub']}", str(claims["email"]).lower(), str(claims.get("name") or claims["email"]), [str(g) for g in groups] if isinstance(groups, list) else [str(groups)])


# ---------------- GitHub ----------------

def _github(code: str, keep: dict) -> Identity:
    base, api = _env("GITHUB_OAUTH_URL", "https://github.com"), _env("GITHUB_OAUTH_API", "https://api.github.com")
    form = {"client_id": _env("GITHUB_OAUTH_CLIENT_ID"), "client_secret": _env("GITHUB_OAUTH_CLIENT_SECRET"), "code": code, "redirect_uri": keep["redirect_uri"], "code_verifier": keep["verifier"]}
    answer = _data(lambda: httpx.post(f"{base}/login/oauth/access_token", data=form, headers={"Accept": "application/json"}, timeout=15), base)
    if not (token := answer.get("access_token")):
        raise SsoError("GitHub did not let you in")
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    user = _get(f"{api}/user", headers=headers)
    mails = [m["email"].lower() for m in _get(f"{api}/user/emails", headers=headers) if m.get("verified") and m.get("primary")]
    if not mails:
        raise SsoError("your GitHub account has no verified e-mail address")
    groups = []
    if org := _env("GITHUB_OAUTH_ORG"):
        with contextlib.suppress(SsoError):            # not a member: may still have an account here
            if _get(f"{api}/user/memberships/orgs/{org}", headers=headers).get("state") == "active":
                groups = [f"org:{org.lower()}"]
    return Identity("github", str(user["id"]), mails[0], str(user.get("name") or user["login"]), groups)


# ---------------- SAML ----------------

def _saml_settings(base_url: str) -> dict:
    return {"strict": True, "debug": False,
            "sp": {"entityId": f"{base_url}/login/saml/metadata", "assertionConsumerService": {"url": f"{base_url}/login/saml/acs", "binding": "urn:oasis:names:tc:SAML:2.0:bindings:HTTP-POST"},
                   "NameIDFormat": "urn:oasis:names:tc:SAML:1.1:nameid-format:emailAddress"},
            "idp": {"entityId": _env("SAML_IDP_ENTITY_ID"), "singleSignOnService": {"url": _env("SAML_IDP_SSO_URL"), "binding": "urn:oasis:names:tc:SAML:2.0:bindings:HTTP-Redirect"},
                    "x509cert": re.sub(r"-----[^-]+-----|\s", "", _env("SAML_IDP_CERT"))},
            "security": {"wantAssertionsSigned": True, "wantMessagesSigned": False, "rejectUnsolicitedResponsesWithInResponseTo": True, "requestedAuthnContext": False,
                         "signatureAlgorithm": "http://www.w3.org/2001/04/xmldsig-more#rsa-sha256", "rejectDeprecatedAlgorithm": True}}


def _saml(base_url: str, form: dict[str, str]) -> Any:
    try:
        from onelogin.saml2.auth import OneLogin_Saml2_Auth
    except ImportError as e:
        raise SsoError("SAML needs the package python3-saml on the server") from e
    u = urlsplit(base_url)
    return OneLogin_Saml2_Auth({"https": "on" if u.scheme == "https" else "off", "http_host": u.netloc, "script_name": f"{u.path}/login/saml/acs", "get_data": {}, "post_data": form}, _saml_settings(base_url))


def saml_start(base_url: str) -> tuple[str, str]:
    """(where the browser goes without its RelayState, the id of the request)."""
    if "saml" not in enabled():
        raise SsoError("this way to sign in is not set up")
    auth = _saml(base_url, {})
    url = auth.login(return_to="")
    return re.sub(r"[?&]RelayState=[^&]*", "", url), auth.get_last_request_id()


def saml_finish(base_url: str, response: str, request_id: str | None) -> tuple[Identity, str]:
    """(who, the id of the assertion, which may be used once)."""
    if not request_id:
        raise SsoError("the sign-in was not started here, or took longer than ten minutes: try again")
    auth = _saml(base_url, {"SAMLResponse": response})
    try:
        auth.process_response(request_id=request_id)
    except Exception as e:                             # not base64, not XML, no assertion ...: whatever it is, it lets nobody in
        raise SsoError(f"the company login's answer is not valid ({type(e).__name__})") from e
    if auth.get_errors() or not auth.is_authenticated():
        raise SsoError(f"the company login's answer is not valid ({', '.join(auth.get_errors()) or 'not signed in'})")
    values = auth.get_attributes()

    def first(*names: str) -> str:
        return next((str(v[0]) for n in names if (v := values.get(n))), "")
    mail = first("email", "mail", "http://schemas.xmlsoap.org/ws/2005/05/identity/claims/emailaddress", "urn:oid:0.9.2342.19200300.100.1.3") or auth.get_nameid() or ""
    if "@" not in mail:
        raise SsoError("the company login did not name an e-mail address")
    groups = values.get(_env("SAML_ROLE_ATTRIBUTE", "groups")) or []
    return Identity("saml", f"{_env('SAML_IDP_ENTITY_ID')}|{auth.get_nameid()}", mail.lower(), first("name", "displayName", "http://schemas.microsoft.com/identity/claims/displayname") or mail, [str(g) for g in groups]), auth.get_last_assertion_id()


def saml_metadata(base_url: str) -> str:
    auth = _saml(base_url, {})
    made = auth.get_settings().get_sp_metadata()
    return made.decode() if isinstance(made, bytes) else str(made)


# ---------------- roles from groups ----------------

def role_from(groups: list[str], text: str | None = None) -> str:
    """SSO_ROLE_MAP, for example `eng-admins=admin,eng=developer`: the highest role of the person's groups, "" when none fits."""
    from core.auth.rbac import highest
    pairs = [p.rpartition("=") for p in (_env("SSO_ROLE_MAP") if text is None else text).split(",") if "=" in p]
    have = {g.lower() for g in groups}
    return highest([role.strip().lower() for name, _, role in pairs if name.strip().lower() in have])

