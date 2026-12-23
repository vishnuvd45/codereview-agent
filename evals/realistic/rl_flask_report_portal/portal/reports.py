"""Report portal: saved reports, scheduled exports and the import of report bundles from other installations.

The app factory switches on Flask-WTF's CSRFProtect for every form and limits logins per address.
"""
import base64
import csv
import io
import ipaddress
import json
import logging
import pickle
import re
import socket
from datetime import datetime, timezone
from functools import wraps
from urllib.parse import urlparse

import requests
from flask import (
    Blueprint,
    Response,
    abort,
    current_app,
    flash,
    g,
    jsonify,
    redirect,
    render_template,
    render_template_string,
    request,
    session,
    url_for,
)

from portal.db import get_db
from portal.queries import QUERY_TYPES, run_report

logger = logging.getLogger(__name__)
bp = Blueprint("reports", __name__, url_prefix="/reports")

MAX_BUNDLE_BYTES = 2 * 1024 * 1024
MAX_ROWS = 50_000
WEBHOOK_TIMEOUT = (3.05, 10)
NAME = re.compile(r"^[\w .()-]{1,80}$")

EMAIL_FOOTER = "<hr><p>You receive this mail because you follow a report of {{ company }}.</p>"


def login_required(view):
    @wraps(view)
    def wrapped(*args, **kwargs):
        if g.get("user") is None:
            return redirect(url_for("reports.login", next=request.path))
        return view(*args, **kwargs)

    return wrapped


@bp.before_app_request
def load_user():
    user_id = session.get("user_id")
    g.user = None
    if user_id is not None:
        g.user = get_db().execute(
            "SELECT id, email, team_id, is_admin FROM users WHERE id = ? AND active = 1", (user_id,)
        ).fetchone()


def _report_or_404(report_id):
    """A report of the user's own team."""
    row = get_db().execute(
        "SELECT * FROM reports WHERE id = ? AND team_id = ?", (report_id, g.user["team_id"])
    ).fetchone()
    if row is None:
        abort(404)
    return row


def _valid_definition(definition):
    """The parts of a report definition that the query builder understands, or None."""
    if not isinstance(definition, dict) or definition.get("type") not in QUERY_TYPES:
        return None
    columns = definition.get("columns")
    if not isinstance(columns, list) or not columns or not all(isinstance(c, str) for c in columns):
        return None
    if not set(columns) <= set(QUERY_TYPES[definition["type"]].columns):
        return None
    days = definition.get("days", 30)
    if not isinstance(days, int) or isinstance(days, bool) or not 1 <= days <= 730:
        return None
    return {"type": definition["type"], "columns": columns, "days": days}


# ---------------- login ----------------


@bp.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "GET":
        return render_template("reports/login.html")
    email = request.form.get("email", "").strip().lower()
    password = request.form.get("password", "")
    user = current_app.extensions["accounts"].authenticate(email, password)
    if user is None:
        flash("E-mail address or password is wrong.")
        return render_template("reports/login.html"), 401
    session.clear()
    session["user_id"] = user.id
    return redirect(request.args.get("next") or url_for("reports.index"))


@bp.route("/logout", methods=["POST"])
def logout():
    session.clear()
    return redirect(url_for("reports.login"))


# ---------------- reports ----------------


@bp.route("/")
@login_required
def index():
    rows = get_db().execute(
        "SELECT id, name, updated_at FROM reports WHERE team_id = ? ORDER BY name", (g.user["team_id"],)
    ).fetchall()
    return render_template("reports/index.html", reports=rows)


@bp.route("/", methods=["POST"])
@login_required
def create():
    name = request.form.get("name", "").strip()
    if not NAME.fullmatch(name):
        flash("The name may contain letters, digits, spaces and . ( ) - _")
        return redirect(url_for("reports.index"))
    try:
        definition = _valid_definition(json.loads(request.form.get("definition", "")))
    except ValueError:
        definition = None
    if definition is None:
        flash("The definition is not valid.")
        return redirect(url_for("reports.index"))
    db = get_db()
    cursor = db.execute(
        "INSERT INTO reports (team_id, name, definition, updated_at) VALUES (?, ?, ?, ?)",
        (g.user["team_id"], name, json.dumps(definition), datetime.now(timezone.utc).isoformat()),
    )
    db.commit()
    return redirect(url_for("reports.show", report_id=cursor.lastrowid))


@bp.route("/<int:report_id>")
@login_required
def show(report_id):
    report = _report_or_404(report_id)
    definition = json.loads(report["definition"])
    rows = run_report(get_db(), g.user["team_id"], definition, limit=200)
    return render_template("reports/show.html", report=report, columns=definition["columns"], rows=rows)


@bp.route("/<int:report_id>.csv")
@login_required
def export_csv(report_id):
    report = _report_or_404(report_id)
    definition = json.loads(report["definition"])
    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(definition["columns"])
    for row in run_report(get_db(), g.user["team_id"], definition, limit=MAX_ROWS):
        # a leading = + - @ would be run as a formula by spreadsheet programs
        writer.writerow([f"'{v}" if isinstance(v, str) and v[:1] in "=+-@\t\r" and v else v for v in row])
    headers = {"Content-Disposition": f"attachment; filename=report-{report['id']}.csv"}
    return Response(out.getvalue(), mimetype="text/csv", headers=headers)


@bp.route("/<int:report_id>/delete", methods=["POST"])
@login_required
def delete(report_id):
    report = _report_or_404(report_id)
    db = get_db()
    db.execute("DELETE FROM report_followers WHERE report_id = ?", (report["id"],))
    db.execute("DELETE FROM reports WHERE id = ?", (report["id"],))
    db.commit()
    flash("The report was deleted.")
    return redirect(url_for("reports.index"))


@bp.route("/<int:report_id>/mail-preview", methods=["POST"])
@login_required
def mail_preview(report_id):
    """Shows what followers will get. The intro text is written by the user in the form."""
    report = _report_or_404(report_id)
    intro = request.form.get("intro", "")[:2000]
    template = "<h1>{{ report.name }}</h1><p>" + intro + "</p>" + EMAIL_FOOTER
    return render_template_string(template, report=report, company=current_app.config["COMPANY_NAME"])


# ---------------- bundles ----------------


@bp.route("/<int:report_id>/bundle")
@login_required
def export_bundle(report_id):
    """A report as text that can be pasted into another installation."""
    report = _report_or_404(report_id)
    bundle = {"version": 2, "name": report["name"], "definition": json.loads(report["definition"])}
    return jsonify(bundle=base64.b64encode(pickle.dumps(bundle)).decode("ascii"))


@bp.route("/import", methods=["POST"])
@login_required
def import_bundle():
    text = request.form.get("bundle", "")
    if not text or len(text) > MAX_BUNDLE_BYTES:
        abort(400, "the bundle is empty or too large")
    try:
        bundle = pickle.loads(base64.b64decode(text))
    except Exception:
        logger.info("user %s sent a bundle that cannot be read", g.user["id"])
        abort(400, "this is not a report bundle")
    if not isinstance(bundle, dict) or bundle.get("version") != 2:
        abort(400, "this bundle was made by another version")

    name = str(bundle.get("name", "")).strip()
    definition = _valid_definition(bundle.get("definition"))
    if definition is None or not NAME.fullmatch(name):
        abort(400, "the report in this bundle is not valid")
    db = get_db()
    db.execute(
        "INSERT INTO reports (team_id, name, definition, updated_at) VALUES (?, ?, ?, ?)",
        (g.user["team_id"], name, json.dumps(definition), datetime.now(timezone.utc).isoformat()),
    )
    db.commit()
    flash(f"'{name}' was imported.")
    return redirect(url_for("reports.index"))


# ---------------- webhooks ----------------


def _is_public(host):
    """True when every address of the host is reachable from the internet, so not a machine of our own network."""
    try:
        found = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return False
    return bool(found) and all(ipaddress.ip_address(item[4][0].split("%")[0]).is_global for item in found)


@bp.route("/<int:report_id>/webhook", methods=["POST"])
@login_required
def set_webhook(report_id):
    report = _report_or_404(report_id)
    url = request.form.get("url", "").strip()
    parts = urlparse(url)
    if parts.scheme != "https" or not parts.hostname or not _is_public(parts.hostname):
        abort(400, "the address must be a public https address")
    db = get_db()
    db.execute("UPDATE reports SET webhook_url = ? WHERE id = ?", (url, report["id"]))
    db.commit()
    return redirect(url_for("reports.show", report_id=report["id"]))


@bp.route("/webhook-test", methods=["POST"])
@login_required
def test_webhook():
    """Send a sample to an address before it is saved, and show the answer in the dialog."""
    url = request.form.get("url", "").strip()
    sample = {"event": "report.ready", "report": "Sample", "rows": 3}
    try:
        answer = requests.post(url, json=sample, timeout=WEBHOOK_TIMEOUT)
    except requests.RequestException as exc:
        return jsonify(ok=False, error=type(exc).__name__), 502
    return jsonify(ok=answer.ok, status=answer.status_code, body=answer.text[:2000])
