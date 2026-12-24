"""Phase 4, feature 4: accounts, roles, single sign-on, the admin pages (app/accounts.py, core/auth/, dashboard/admin.py)."""
import base64
import datetime
import json
import os
import re
import time
from types import SimpleNamespace
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

import cli
from app import accounts, db, pr_state, store
from app.main import app
from core.auth import rbac, sso
from core.auth.secrets_box import Box, check_password, hash_password

PASSWORD = "correct horse battery"


@pytest.fixture(autouse=True)
def on(monkeypatch, tmp_path):
    monkeypatch.setenv("ACCOUNTS", "true")
    monkeypatch.setenv("SECRET_KEY", "k" * 48)
    for name in [n for n in os.environ if n.startswith(("OIDC_", "SAML_", "GITHUB_OAUTH", "SSO_", "ADMIN_"))]:
        monkeypatch.delenv(name)
    with store._write(), db.session() as s:
        for table in (db.SessionRow, db.ApiTokenRow, db.UserRow, db.OrgSettingRow, db.StoredKeyRow, db.AuditRow):
            s.execute(delete(table))
    yield
    with store._write(), db.session() as s:
        s.execute(delete(db.OrgSettingRow))
        s.execute(delete(db.StoredKeyRow))
    accounts.apply_keys()


def browser(user=None, host="127.0.0.1"):
    c = TestClient(app, base_url="http://localhost:8000", follow_redirects=False, client=(host, 1), headers={"Origin": "http://localhost:8000"})
    if user:
        c.cookies.set(accounts.COOKIE, accounts.open_session(user))
    return c


def person(role, email=""):
    return accounts.add_user(email or f"{role}@x.org", role, PASSWORD)


def log(action):
    return [r for r in store.audit_log(1000) if r["action"] == action]


# ---------------- roles ----------------

def test_every_role_has_the_rights_of_the_ones_before():
    for permission, first in rbac.NEEDS.items():
        assert [rbac.may(r, permission) for r in rbac.ROLES] == [i >= rbac.ROLES.index(first) for i in range(4)]
    assert not rbac.may("root", "dashboard.view") and rbac.highest(["viewer", "manager", "nonsense"]) == "manager" and rbac.highest([]) == ""


@pytest.mark.parametrize("role,may", [("viewer", set()), ("developer", {"run", "rate"}), ("manager", {"run", "rate", "delete"}), ("admin", {"run", "rate", "delete", "audit"})])
def test_the_rest_api_follows_the_role(role, may):
    c = browser(person(role))
    assert c.get("/api/reviews").status_code == 200
    got = {"run": c.post("/api/reviews", json={"filename": "a.py", "code": ""}), "rate": c.post("/api/reviews/none/feedback", json={}), "delete": c.delete("/api/reviews/none"), "audit": c.get("/api/audit")}
    assert {k for k, r in got.items() if r.status_code != 403} == may
    if role == "viewer":
        assert "review.run" in got["run"].json()["detail"]


def test_nobody_gets_in_without_signing_in_not_even_from_this_machine():
    c = browser()
    assert c.get("/api/reviews").status_code == 401 and c.get("/api/health").status_code == 200 and c.get("/healthz").status_code in (200, 404)
    assert c.get("/").headers["location"] == "/login?next=/" and c.get("/docs").status_code == 303
    assert c.get("/dashboard/overview").headers["location"].startswith("/login?next=%2Fdashboard") and c.get("/admin/people").status_code == 303
    assert c.get("/dashboard/overview", headers={"HX-Request": "true"}).headers["hx-redirect"].startswith("/login")


def test_without_accounts_everything_is_as_before(monkeypatch):
    monkeypatch.delenv("ACCOUNTS")
    c = browser()
    assert c.get("/api/reviews").status_code == 200 and c.get("/").status_code == 200 and c.get("/dashboard/overview").status_code == 200
    assert c.get("/login").status_code == 404 and c.get("/admin/people").status_code == 404 and c.post("/admin/people").status_code == 404


# ---------------- signing in with a password ----------------

def test_sign_in_and_out():
    person("developer")
    c = browser()
    assert "Password" in c.get("/login?next=/dashboard/team").text
    bad = c.post("/login", data={"email": "developer@x.org", "password": "wrong"})
    nobody = c.post("/login", data={"email": "nobody@x.org", "password": "wrong"})
    assert bad.status_code == nobody.status_code == 401 and "is wrong" in bad.text and bad.text == nobody.text
    r = c.post("/login", data={"email": " Developer@X.org ", "password": PASSWORD, "next": "/dashboard/team"})
    cookie = r.headers["set-cookie"].lower()
    assert r.headers["location"] == "/dashboard/team" and "httponly" in cookie and "samesite=lax" in cookie
    assert c.get("/dashboard/overview").status_code == 200 and "developer@x.org" in c.get("/dashboard/overview").text and "Administration" not in c.get("/dashboard/overview").text
    token = c.cookies.get(accounts.COOKIE)
    with db.session() as s:
        assert token not in [r.hash for r in s.scalars(select(db.SessionRow))]
    assert c.post("/logout").headers["location"] == "/login" and accounts.of_session(token) is None
    assert len(log("login")) == 1 and len(log("login.failed")) == 2


@pytest.mark.parametrize("to", ["https://evil.example", "//evil.example", "/\\evil.example", "javascript:alert(1)", "/a\r\nX: y"])
def test_the_way_back_stays_on_this_server(to):
    person("viewer")
    assert browser().post("/login", data={"email": "viewer@x.org", "password": PASSWORD, "next": to}).headers["location"] == "/"


def test_forms_of_other_pages_are_refused():
    c = browser(person("admin"))
    for headers in ({"Origin": "https://evil.example"}, {"Origin": "null"}, {"Origin": "", "Sec-Fetch-Site": "cross-site"}):
        assert c.post("/admin/people", data={"do": "add", "email": "e@evil.example", "role": "admin", "password": PASSWORD}, headers=headers).status_code == 403
        assert c.delete("/api/reviews/none", headers=headers).status_code == 403
    assert len(accounts.users()) == 1


def test_guessing_is_slowed_down(monkeypatch):
    from app.auth import limiter
    limiter.reset()
    c = browser()
    codes = [c.post("/login", data={"email": "a@x.org", "password": "x"}).status_code for _ in range(12)]
    limiter.reset()
    assert codes[0] == 401 and codes[-1] == 429


def test_a_session_ends(monkeypatch):
    u = person("viewer")
    c = browser(u)
    assert c.get("/account").status_code == 200
    with store._write(), db.session() as s:
        s.scalars(select(db.SessionRow)).one().expires = time.time() - 1
    assert c.get("/account").status_code == 303
    c = browser(u)
    person("admin")
    accounts.change_user(u.id, "t", active=False)
    assert c.get("/account").status_code == 303 and accounts.login("viewer@x.org", PASSWORD) is None


def test_passwords():
    h = hash_password(PASSWORD)
    assert check_password(PASSWORD, h) and not check_password("x", h) and not check_password(PASSWORD, None) and not check_password("x", "broken") and PASSWORD not in h and h != hash_password(PASSWORD)
    with pytest.raises(ValueError):
        hash_password("short")


# ---------------- the admin pages ----------------

def test_people(monkeypatch):
    admin = person("admin")
    c = browser(admin)
    r = c.post("/admin/people", data={"do": "add", "email": "New@x.org", "role": "viewer", "password": PASSWORD})
    assert "new@x.org can sign in now" in r.text
    new = next(u for u in accounts.users() if u.email == "new@x.org")
    assert "is Manager now" in c.post("/admin/people", data={"do": "role", "id": new.id, "role": "manager"}).text
    for data, words in (({"do": "add", "email": "new@x.org", "role": "viewer", "password": PASSWORD}, "has an account"), ({"do": "add", "email": "<b>", "role": "viewer", "password": PASSWORD}, "not an e-mail"),
                        ({"do": "add", "email": "b@x.org", "role": "root", "password": PASSWORD}, "a role is one of"), ({"do": "add", "email": "b@x.org", "role": "viewer", "password": "short"}, "at least 12"),
                        ({"do": "add", "email": "b@x.org", "role": "viewer"}, "needs a password"), ({"do": "role", "id": admin.id, "role": "viewer"}, "last admin"), ({"do": "block", "id": admin.id}, "last admin"),
                        ({"do": "role", "id": "9999", "role": "viewer"}, "no such person")):
        r = c.post("/admin/people", data=data)
        assert r.status_code == 400 and words in r.text, words
    m = browser(next(u for u in accounts.users() if u.email == "new@x.org"))
    assert m.get("/admin/settings").status_code == 200 and m.get("/admin/people").status_code == 403 and m.post("/admin/people", data={"do": "role", "id": new.id, "role": "admin"}).status_code == 403
    assert "blocked" not in c.post("/admin/people", data={"do": "block", "id": new.id}).text and m.get("/admin/settings").status_code == 303
    assert [json.loads(json.dumps(r["detail"])) for r in log("user.change")][-1] == {"role": ["viewer", "manager"]} and log("user.add")[0]["target"] == "new@x.org"


def test_settings_hold_for_reviews(monkeypatch):
    c = browser(person("manager"))
    r = c.post("/admin/settings", data={"mode": "fast", "threshold": "critical", "blocked": "secrets/\n*.gen.py\n\n"})
    assert r.status_code == 200 and accounts.org() == accounts.Org("fast", "critical", ("secrets/", "*.gen.py"), ())
    assert "secrets/\n*.gen.py" in c.get("/admin/settings").text
    for data in ({"mode": "wild"}, {"threshold": "x"}, {"blocked": "!secrets/"}):
        assert c.post("/admin/settings", data=data).status_code == 400
    r = c.post("/api/reviews", json={"filename": "secrets/a.py", "code": "x = 1"})
    assert r.status_code == 403 and "not reviewed" in r.json()["detail"]
    assert log("settings.change")[0]["actor"] == "manager@x.org"


def test_a_repository_can_be_switched_off(monkeypatch):
    pr_state.save_review("acme/off", 1, sha="s", record={}, policy={}, blocked=False)
    c = browser(person("admin"))
    assert "not reviewed any more" in c.post("/admin/repositories", data={"do": "pause", "repo": "acme/off"}).text and accounts.org().paused == ("acme/off",)
    assert c.post("/admin/repositories", data={"do": "pause", "repo": "un/known"}).status_code == 400
    assert "no settings for tickets" in c.post("/admin/repositories", data={"do": "tickets", "repo": "acme/off"}).text
    assert browser(person("manager")).post("/admin/repositories", data={"do": "resume", "repo": "acme/off"}).status_code == 403
    import hashlib
    import hmac

    from app.api import github
    monkeypatch.setattr(github, "get_settings", lambda: SimpleNamespace(github_enabled=True, github_webhook_secret="s"))
    body = json.dumps({"action": "opened", "installation": {"id": 1}, "repository": {"full_name": "acme/off"}, "pull_request": {"number": 1, "head": {"sha": "abc"}}}).encode()
    r = c.post("/webhook", content=body, headers={"X-GitHub-Event": "pull_request", "X-GitHub-Delivery": "off-1", "X-Hub-Signature-256": "sha256=" + hmac.new(b"s", body, hashlib.sha256).hexdigest()})
    assert "switched off" in r.json()["msg"]
    c.post("/admin/repositories", data={"do": "resume", "repo": "acme/off"})
    assert accounts.org().paused == ()


def test_keys_are_encrypted_and_never_shown(monkeypatch):
    from app.config import get_settings
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.setenv("GROQ_API_KEY", "from-environment")
    c = browser(person("admin"))
    secret = "sk-very-secret-value-1234"
    assert "is stored" in c.post("/admin/keys", data={"name": "OPENAI_API_KEY", "value": secret}).text
    assert secret not in c.get("/admin/keys").text and "1234" in c.get("/admin/keys").text
    with db.session() as s:
        row = s.get(db.StoredKeyRow, "OPENAI_API_KEY")
        assert secret not in row.locked and secret not in json.dumps(store.audit_log(100))
    assert get_settings().openai_api_key == secret and get_settings().llm_provider == "ollama"       # a key does not switch a provider on
    c.post("/admin/keys", data={"name": "GROQ_API_KEY", "value": "stored-value-stored"})
    assert os.environ["GROQ_API_KEY"] == "from-environment"
    monkeypatch.setenv("SECRET_KEY", "z" * 48)
    os.environ.pop("OPENAI_API_KEY")
    accounts._from_store.discard("OPENAI_API_KEY")
    assert "OPENAI_API_KEY" not in accounts.apply_keys()
    monkeypatch.setenv("SECRET_KEY", "k" * 48)
    assert "OPENAI_API_KEY" in accounts.apply_keys()
    assert "is removed" in c.post("/admin/keys", data={"name": "OPENAI_API_KEY", "value": ""}).text and "OPENAI_API_KEY" not in os.environ
    for name in ("GITHUB_PRIVATE_KEY", "SECRET_KEY", "PATH"):
        assert c.post("/admin/keys", data={"name": name, "value": "x"}).status_code == 400


def test_the_key_file(tmp_path, monkeypatch):
    monkeypatch.delenv("SECRET_KEY")
    a = Box(str(tmp_path), "keys")
    locked = a.lock("hello")
    assert Box(str(tmp_path), "keys").open(locked) == "hello" and Box(str(tmp_path), "other").open(locked) is None and a.open(locked[:-4] + "AAAA") is None
    assert os.name == "nt" or (tmp_path / "secret.key").stat().st_mode & 0o777 == 0o600
    monkeypatch.setenv("SECRET_KEY", "short")
    with pytest.raises(RuntimeError):
        Box(str(tmp_path), "keys")


def test_the_audit_log():
    c = browser(person("admin"))
    store.audit("=cmd|' /C calc'!A0", "evil", "x")
    for i in range(105):
        store.audit("bulk", "many", str(i))
    page = c.get("/admin/audit?q=many").text
    older = re.search(r'href="\?([^"]*before=\d+)"', page)[1].replace("&amp;", "&")
    assert page.count("<td>bulk</td>") == 100 and c.get(f"/admin/audit?{older}").text.count("<td>bulk</td>") == 5
    r = c.get("/admin/audit.csv?q=evil")
    assert "'=cmd" in r.text and "time,person,action" in r.text and log("audit.export") and c.get("/admin/audit?q=%25").text.count("<td>bulk</td>") == 0
    assert browser(person("manager")).get("/admin/audit.csv").status_code == 403


def test_tokens_for_programs():
    u = person("developer")
    c = browser(u)
    token = re.search(r"cra_[\w-]+", c.post("/account", data={"do": "token", "name": "laptop"}).text)[0]
    assert token not in c.get("/account").text
    p = TestClient(app, client=("10.0.0.1", 1))
    assert p.get("/api/reviews", headers={"X-API-Key": token}).status_code == 200 and p.delete("/api/reviews/x", headers={"Authorization": f"Bearer {token}"}).status_code == 403
    assert p.get("/api/reviews", headers={"X-API-Key": "cra_wrong"}).status_code == 401 and accounts.tokens(u)[0]["last_used"]
    other = browser(person("viewer"))
    other.post("/account", data={"do": "drop", "id": accounts.tokens(u)[0]["id"]})
    assert accounts.of_token(token)
    c.post("/account", data={"do": "drop", "id": accounts.tokens(u)[0]["id"]})
    assert accounts.of_token(token) is None


def test_ones_own_password():
    u = person("viewer")
    c = browser(u)
    assert "is wrong" in c.post("/account", data={"do": "password", "old": "x", "new": "another long one"}).text
    assert c.post("/account", data={"do": "password", "old": PASSWORD, "new": "another long one"}).headers["location"] == "/login"
    assert c.get("/account").status_code == 303 and accounts.login("viewer@x.org", "another long one")


def test_the_first_admin_on_the_command_line(monkeypatch, capsys):
    monkeypatch.setenv("ADMIN_PASSWORD", "short")
    assert cli.main(["--create-admin", "root@x.org"]) == 2
    monkeypatch.setenv("ADMIN_PASSWORD", PASSWORD)
    assert cli.main(["--create-admin", "root@x.org"]) == 0 and accounts.users()[0].role == "admin"
    person("viewer")
    assert cli.main(["--create-admin", "viewer@x.org"]) == 0 and all(u.role == "admin" for u in accounts.users())


# ---------------- OpenID Connect, with an identity provider of our own ----------------

@pytest.fixture
def idp(monkeypatch):
    key = rsa.generate_private_key(65537, 2048)
    jwk = {**json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key())), "kid": "k1", "use": "sig", "alg": "RS256"}
    state = SimpleNamespace(key=key, claims={}, header={"kid": "k1"}, asked=[], nonce="", alg="RS256", issuer="https://idp.example")

    def get(url, **kw):
        if url.endswith("/.well-known/openid-configuration"):
            return httpx.Response(200, json={"issuer": state.issuer, "authorization_endpoint": "https://idp.example/auth", "token_endpoint": "https://idp.example/token", "jwks_uri": "https://idp.example/keys"})
        assert url == "https://idp.example/keys"
        return httpx.Response(200, json={"keys": [jwk]})

    def post(url, data, **kw):
        state.asked.append(data)
        now = int(time.time())
        claims = {"iss": "https://idp.example", "aud": "client", "sub": "u1", "exp": now + 300, "iat": now, "nonce": state.nonce, "email": "Ann@x.org", "email_verified": True, "name": "Ann", **state.claims}
        return httpx.Response(200, json={"id_token": jwt.encode({k: v for k, v in claims.items() if v is not None}, state.key if state.alg == "RS256" else "s" * 32, algorithm=state.alg, headers=state.header)})
    monkeypatch.setattr(sso, "httpx", SimpleNamespace(get=get, post=post, HTTPError=httpx.HTTPError))
    for k, v in {"OIDC_ISSUER": "https://idp.example", "OIDC_CLIENT_ID": "client", "OIDC_CLIENT_SECRET": "secret", "SSO_ALLOWED_DOMAINS": "x.org"}.items():
        monkeypatch.setenv(k, v)
    return state


def go(c, idp, provider="oidc", to="/dashboard/team", **change):
    r = c.get(f"/login/{provider}?next={to}")
    assert r.status_code == 303, r.text
    q = {k: v[0] for k, v in parse_qs(urlsplit(r.headers["location"]).query).items()}
    if idp:
        idp.nonce = q.get("nonce", "")
    return c.get(f"/login/{provider}/callback", params={"code": "c", "state": q["state"], **change}), q


def test_single_sign_on_makes_an_account_with_the_role_of_the_groups(idp, monkeypatch):
    monkeypatch.setenv("SSO_ROLE_MAP", "eng=developer, leads=manager")
    idp.claims = {"groups": ["eng", "Leads"]}
    c = browser()
    r, q = go(c, idp)
    assert r.headers["location"] == "/dashboard/team" and c.get("/dashboard/team").status_code == 200
    u, = accounts.users()
    assert (u.email, u.role, u.provider, u.name, u.has_password) == ("ann@x.org", "manager", "oidc", "Ann", False)
    import hashlib
    assert q["code_challenge"] == base64.urlsafe_b64encode(hashlib.sha256(idp.asked[0]["code_verifier"].encode()).digest()).rstrip(b"=").decode() and q["redirect_uri"] == "http://localhost:8000/login/oidc/callback"
    idp.claims = {"groups": ["eng"], "email": "ann.new@x.org"}
    go(browser(), idp)
    assert [(u.email, u.role) for u in accounts.users()] == [("ann@x.org", "developer")]                  # the same person, by the provider's own id


@pytest.mark.parametrize("claims,change,words", [
    ({"nonce": "other"}, {}, "another sign-in"), ({"aud": "somebody-else"}, {}, "not valid"), ({"iss": "https://evil.example"}, {}, "not valid"), ({"exp": 1}, {}, "not valid"), ({"email_verified": False}, {}, "verified e-mail"),
    ({"email": None}, {}, "verified e-mail"), ({}, {"state": "x"}, "not started here"), ({}, {"code": ""}, "did not let you in"), ({"email": "ann@other.org"}, {}, "no account here"), ({"sub": None}, {}, "not valid")])
def test_a_bad_answer_lets_nobody_in(idp, claims, change, words):
    idp.claims = claims
    r, _ = go(browser(), idp, **change)
    assert r.status_code == 401 and words in r.text and accounts.COOKIE not in r.headers.get("set-cookie", "") and not accounts.users()


def test_a_forged_token_lets_nobody_in(idp):
    idp.key = rsa.generate_private_key(65537, 2048)
    assert go(browser(), idp)[0].status_code == 401
    idp.alg = "HS256"
    assert go(browser(), idp)[0].status_code == 401
    idp.header = {"kid": "other"}
    assert "does not publish" in go(browser(), idp)[0].text
    idp.issuer = "https://evil.example"
    assert "another issuer" in browser().get("/login/oidc").text and not accounts.users()


def test_an_invited_person_and_a_blocked_one(idp):
    accounts.add_user("ann@other.org", "manager")
    idp.claims = {"email": "ann@other.org"}
    assert go(browser(), idp)[0].status_code == 303 and accounts.users()[0].role == "manager"
    accounts.change_user(accounts.users()[0].id, "t", active=False)
    assert go(browser(), idp)[0].status_code == 401
    idp.claims = {"email": "ann@other.org", "sub": "u2"}
    accounts.change_user(accounts.users()[0].id, "t", active=True)
    assert "belongs to another account" in go(browser(), idp)[0].text


def test_admins_by_address(idp, monkeypatch):
    monkeypatch.setenv("ADMIN_EMAILS", "ann@x.org")
    monkeypatch.setenv("SSO_ALLOWED_DOMAINS", "")
    go(browser(), idp)
    assert accounts.users()[0].role == "admin" and "Continue with Single sign-on" in browser().get("/login").text


# ---------------- GitHub ----------------

def test_github(monkeypatch):
    answers = {"/user": {"id": 7, "login": "ann", "name": None}, "/user/emails": [{"email": "a@spam.org", "verified": False, "primary": False}, {"email": "ann@x.org", "verified": True, "primary": True}], "/user/memberships/orgs/acme": {"state": "active"}}

    def get(url, **kw):
        assert kw["headers"]["Authorization"] == "Bearer gho"
        found = answers.get(url.removeprefix("https://api.github.com"))
        return httpx.Response(200, json=found) if found is not None else httpx.Response(404, json={})
    monkeypatch.setattr(sso, "httpx", SimpleNamespace(get=get, post=lambda *a, **k: httpx.Response(200, json={"access_token": "gho"}), HTTPError=httpx.HTTPError))
    monkeypatch.setenv("GITHUB_OAUTH_CLIENT_ID", "id")
    monkeypatch.setenv("GITHUB_OAUTH_CLIENT_SECRET", "s")
    assert "no account here" in go(browser(), None, "github")[0].text
    monkeypatch.setenv("GITHUB_OAUTH_ORG", "acme")
    monkeypatch.setenv("SSO_ROLE_MAP", "org:acme=developer")
    r, q = go(browser(), None, "github")
    assert r.status_code == 303 and "read:org" in q["scope"] and (accounts.users()[0].name, accounts.users()[0].role) == ("ann", "developer")
    answers.pop("/user/memberships/orgs/acme")
    answers["/user"] = {"id": 8, "login": "eve", "name": "Eve"}
    answers["/user/emails"] = [{"email": "eve@y.org", "verified": True, "primary": True}]
    assert go(browser(), None, "github")[0].status_code == 401
    answers["/user/emails"][0]["verified"] = False
    assert "no verified e-mail" in go(browser(), None, "github")[0].text


# ---------------- SAML, with signed answers ----------------

@pytest.fixture
def saml(monkeypatch):
    utils = pytest.importorskip("onelogin.saml2.utils", reason="needs python3-saml").OneLogin_Saml2_Utils
    key = rsa.generate_private_key(65537, 2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "idp")])
    now = datetime.datetime.now(datetime.UTC)
    cert = x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key()).serial_number(1).not_valid_before(now - datetime.timedelta(1)).not_valid_after(now + datetime.timedelta(1)).sign(key, hashes.SHA256())
    pem = cert.public_bytes(serialization.Encoding.PEM).decode()
    private = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.TraditionalOpenSSL, serialization.NoEncryption()).decode()
    for k, v in {"SAML_IDP_ENTITY_ID": "https://idp.example/meta", "SAML_IDP_SSO_URL": "https://idp.example/sso", "SAML_IDP_CERT": pem, "SSO_ALLOWED_DOMAINS": "x.org", "SSO_ROLE_MAP": "admins=admin"}.items():
        monkeypatch.setenv(k, v)

    def answer(request_id, sign=True, audience="http://localhost:8000/login/saml/metadata", number="_a1", mail="ann@x.org", late=False):
        def t(minutes):
            return (now + datetime.timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")
        acs = "http://localhost:8000/login/saml/acs"
        end = t(-5) if late else t(5)
        assertion = (f'<saml:Assertion xmlns:saml="urn:oasis:names:tc:SAML:2.0:assertion" ID="{number}" Version="2.0" IssueInstant="{t(0)}"><saml:Issuer>https://idp.example/meta</saml:Issuer>'
                     f'<saml:Subject><saml:NameID Format="urn:oasis:names:tc:SAML:1.1:nameid-format:emailAddress">{mail}</saml:NameID><saml:SubjectConfirmation Method="urn:oasis:names:tc:SAML:2.0:cm:bearer">'
                     f'<saml:SubjectConfirmationData NotOnOrAfter="{end}" Recipient="{acs}" InResponseTo="{request_id}"/></saml:SubjectConfirmation></saml:Subject><saml:Conditions NotBefore="{t(-10)}" NotOnOrAfter="{end}">'
                     f'<saml:AudienceRestriction><saml:Audience>{audience}</saml:Audience></saml:AudienceRestriction></saml:Conditions><saml:AuthnStatement AuthnInstant="{t(0)}" SessionIndex="_s"><saml:AuthnContext>'
                     '<saml:AuthnContextClassRef>urn:oasis:names:tc:SAML:2.0:ac:classes:Password</saml:AuthnContextClassRef></saml:AuthnContext></saml:AuthnStatement><saml:AttributeStatement>'
                     '<saml:Attribute Name="groups"><saml:AttributeValue>admins</saml:AttributeValue></saml:Attribute><saml:Attribute Name="name"><saml:AttributeValue>Ann</saml:AttributeValue></saml:Attribute>'
                     '</saml:AttributeStatement></saml:Assertion>')
        if sign:
            signed = utils.add_sign(assertion, private, pem, sign_algorithm="http://www.w3.org/2001/04/xmldsig-more#rsa-sha256", digest_algorithm="http://www.w3.org/2001/04/xmlenc#sha256")
            assertion = re.sub(r"^<\?xml[^>]*\?>\s*", "", signed.decode() if isinstance(signed, bytes) else signed)
        return base64.b64encode((f'<samlp:Response xmlns:samlp="urn:oasis:names:tc:SAML:2.0:protocol" xmlns:saml="urn:oasis:names:tc:SAML:2.0:assertion" ID="_r{number}" Version="2.0" IssueInstant="{t(0)}" Destination="{acs}" '
                                 f'InResponseTo="{request_id}"><saml:Issuer>https://idp.example/meta</saml:Issuer><samlp:Status><samlp:StatusCode Value="urn:oasis:names:tc:SAML:2.0:status:Success"/></samlp:Status>{assertion}</samlp:Response>').encode()).decode()
    return answer


def test_the_company_login(saml):
    c = browser()
    r = c.get("/login/saml?next=/dashboard/team")
    q = {k: v[0] for k, v in parse_qs(urlsplit(r.headers["location"]).query).items()}
    assert r.headers["location"].startswith("https://idp.example/sso?") and "SAMLRequest" in q
    number = accounts.box("saml").open_data(q["RelayState"], 600)["request"]

    def back(answer, relay=q["RelayState"]):              # the form comes from the identity provider's page
        return browser().post("/login/saml/acs", data={"SAMLResponse": answer, "RelayState": relay}, headers={"Origin": "https://idp.example"})
    for bad, words in ((saml(number, sign=False), "not valid"), (saml("_other"), "not valid"), (saml(number, audience="https://other"), "not valid"), (saml(number, late=True), "not valid"), ("nonsense", "not valid")):
        r = back(bad)
        assert r.status_code == 401 and words in r.text and not accounts.users()
    assert "not started here" in back(saml(number), "x").text
    tampered = base64.b64encode(base64.b64decode(saml(number)).replace(b"ann@x.org", b"eve@x.org")).decode()
    assert back(tampered).status_code == 401
    good = saml(number, number=f"_a{time.time_ns()}")
    r = back(good)
    assert r.headers["location"] == "/dashboard/team" and (accounts.users()[0].email, accounts.users()[0].role) == ("ann@x.org", "admin")
    assert "used already" in back(good).text
    assert "AssertionConsumerService" in c.get("/login/saml/metadata").text


def test_saml_without_its_package(monkeypatch):
    import sys
    for k in ("SAML_IDP_ENTITY_ID", "SAML_IDP_SSO_URL", "SAML_IDP_CERT"):
        monkeypatch.setenv(k, "https://x")
    monkeypatch.setitem(sys.modules, "onelogin.saml2.auth", None)
    assert "python3-saml" in browser().get("/login/saml").text
