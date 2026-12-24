"""Correct and wrong findings in the words of 3B to 32B open models, on small snippets.

GOOD and BAD were used to repair the verifier; FRESH was written afterwards and checks that the repairs are general.
tests/test_findings_survive.py runs them through everything that happens to a finding after the agent."""
from core.models import RawFinding

S = {}
S["api.py"] = '''\
import hashlib
import hmac
import logging
import pickle
import httpx
from fastapi import APIRouter, Depends, HTTPException
from app.deps import get_db, current_user
from app.models import Invoice, Order

router = APIRouter()
log = logging.getLogger(__name__)


@router.get("/invoices/{invoice_id}")
async def get_invoice(invoice_id: int, db=Depends(get_db), user=Depends(current_user)):
    invoice = await db.get(Invoice, invoice_id)
    if invoice is None:
        raise HTTPException(404)
    return invoice


@router.delete("/orders/{order_id}")
async def delete_order(order_id: int, db=Depends(get_db)):
    order = await db.get(Order, order_id)
    await db.delete(order)
    db.commit()
    return {"ok": True}


@router.get("/orders")
async def list_orders(status: str, db=Depends(get_db), user=Depends(current_user)):
    query = Order.select().where(Order.status == status)
    rows = await db.fetch_all(query)
    return rows


@router.post("/hooks/payment")
async def payment_hook(payload: dict, signature: str, db=Depends(get_db)):
    digest = hmac.new(settings.webhook_key, str(payload).encode(), hashlib.sha256).hexdigest()
    if digest != signature:
        raise HTTPException(401)
    order = await db.get(Order, payload["order_id"])
    order.paid_total += payload["amount"]
    await db.commit()


@router.post("/preview")
async def preview(target: str):
    async with httpx.AsyncClient() as client:
        r = await client.get(target)
    return r.text


@router.post("/login")
async def login(name: str, password: str, db=Depends(get_db)):
    log.info("login attempt %s %s", name, password)
    user = await check(db, name, password)
    return {"token": jwt.encode({"sub": user.id}, settings.jwt_key)}


@router.post("/restore")
async def restore(request):
    state = pickle.loads(await request.body())
    return state
'''
S["shop.py"] = '''\
import os
import re
import sqlite3
import zipfile
from datetime import datetime
from lxml import etree
from flask import Flask, request, redirect, render_template_string, session

app = Flask(__name__)
cache = {}


def reserve(db, sku, qty):
    row = db.execute("SELECT stock FROM items WHERE sku = ?", (sku,)).fetchone()
    if row["stock"] >= qty:
        db.execute("UPDATE items SET stock = stock - ? WHERE sku = ?", (qty, sku))
        db.commit()
        return True
    return False


def transfer(db, src, dst, amount):
    db.execute("UPDATE accounts SET total = total - ? WHERE id = ?", (amount, src))
    db.commit()
    db.execute("UPDATE accounts SET total = total + ? WHERE id = ?", (amount, dst))
    db.commit()


@app.route("/hello")
def hello():
    name = request.args.get("name", "")
    return render_template_string("Hi " + name)


@app.route("/next")
def go_next():
    return redirect(request.args["next"])


@app.route("/greet")
def greet():
    return f"<h1>Welcome {request.args.get('name')}</h1>"


def unpack(upload, dest):
    with zipfile.ZipFile(upload) as z:
        for member in z.namelist():
            target = os.path.join(dest, member)
            with open(target, "wb") as out:
                out.write(z.read(member))


def parse_feed(body):
    parser = etree.XMLParser(resolve_entities=True)
    return etree.fromstring(body, parser)


def report(db, sort):
    sql = f"""
        SELECT id, name, price
        FROM items
        WHERE active = 1
        ORDER BY {sort}
    """
    rows = []
    for tries in range(3):
        try:
            conn = sqlite3.connect(db)
            break
        except sqlite3.Error:
            pass
    rows = conn.execute(sql).fetchall()
    return rows


def line_total(price, qty, tax):
    return round(float(price) * qty * (1 + tax), 2)


def is_expired(token):
    return token.expires_at < datetime.now()


def valid_email(text):
    return re.match(r"^([a-zA-Z0-9]+)+@example.com$", text) is not None


def dashboard(tenant, user_id):
    key = f"dash:{user_id}"
    if key in cache:
        return cache[key]
    cache[key] = build(tenant, user_id)
    return cache[key]


def sign_in(user):
    session["uid"] = user.id
    return redirect("/home")


def order_names(db, orders):
    out = []
    for o in orders:
        c = db.execute("SELECT name FROM customers WHERE id = ?", (o.customer_id,)).fetchone()
        out.append(c["name"])
    return out


def save_profile(user, data):
    for k, v in data.items():
        setattr(user, k, v)
    user.save()
'''
S["server.ts"] = '''\
import express from "express";
import { execSync } from "node:child_process";
import { prisma } from "./db";
import { sendMail } from "./mail";

export const app = express();

app.get("/api/users/:id", async (req, res) => {
  const user = await prisma.user.findUnique({ where: { id: req.params.id } });
  res.json(user);
});

app.patch("/api/users/:id", async (req, res) => {
  const user = await prisma.user.update({
    where: { id: req.params.id },
    data: req.body,
  });
  res.json(user);
});

app.get("/search", (req, res) => {
  res.send("<p>No results for " + req.query.q + "</p>");
});

app.post("/invite", async (req, res) => {
  sendMail(req.body.email, "Welcome");
  res.json({ ok: true });
});

export function merge(target: any, source: any): any {
  for (const key in source) {
    if (typeof source[key] === "object") {
      target[key] = merge(target[key] || {}, source[key]);
    } else {
      target[key] = source[key];
    }
  }
  return target;
}

export function thumb(name: string): Buffer {
  return execSync(`convert ${name} -resize 100 out.png`);
}

export async function charge(orderId: string, cents: number) {
  const order = await prisma.order.findUnique({ where: { id: orderId } });
  if (order.status === "open") {
    await stripe.charges.create({ amount: cents * 100, currency: "usd" });
    await prisma.order.update({ where: { id: orderId }, data: { status: "paid" } });
  }
}

app.get("/file", (req, res) => {
  res.sendFile("/srv/public/" + req.query.name);
});

app.use((err, req, res, next) => {
  res.status(500).json({ error: err.stack });
});
'''
S["Panel.tsx"] = '''\
import { useEffect, useState } from "react";

export function Panel({ note, url }: Props) {
  const [n, setN] = useState(0);
  const [width, setWidth] = useState(0);

  useEffect(() => {
    setInterval(() => setN(n + 1), 1000);
  }, []);

  useEffect(() => {
    window.addEventListener("resize", () => setWidth(window.innerWidth));
  }, []);

  return (
    <section>
      <div dangerouslySetInnerHTML={{ __html: note.body }} />
      <a href={url}>Open</a>
    </section>
  );
}
'''
S["store.go"] = '''\
package store

import (
	"database/sql"
	"fmt"
	"net/http"
	"os/exec"
)

func FindUser(db *sql.DB, name string) (*sql.Rows, error) {
	q := fmt.Sprintf("SELECT id FROM users WHERE name = '%s'", name)
	return db.Query(q)
}

func Names(db *sql.DB) []string {
	rows, _ := db.Query("SELECT name FROM users")
	var out []string
	for rows.Next() {
		var s string
		rows.Scan(&s)
		out = append(out, s)
	}
	return out
}

func Ping(w http.ResponseWriter, r *http.Request) {
	out, _ := exec.Command("sh", "-c", "ping -c1 "+r.URL.Query().Get("host")).Output()
	w.Write(out)
}

var hits = map[string]int{}

func Count(w http.ResponseWriter, r *http.Request) {
	hits[r.URL.Path]++
	fmt.Fprintln(w, hits[r.URL.Path])
}

func Move(db *sql.DB, a, b string) error {
	tx, err := db.Begin()
	if err != nil {
		return err
	}
	tx.Exec("UPDATE t SET owner = $1 WHERE id = $2", b, a)
	tx.Commit()
	return nil
}
'''
S["AccountController.java"] = '''\
package com.shop;

import org.springframework.web.bind.annotation.*;

@RestController
public class AccountController {
    private final AccountRepository accounts;

    @DeleteMapping("/accounts/{id}")
    public void remove(@PathVariable Long id) {
        accounts.deleteById(id);
    }

    @GetMapping("/export")
    public String export(@RequestParam String host) throws Exception {
        Process p = new ProcessBuilder("sh", "-c", "curl " + host).start();
        return new String(p.getInputStream().readAllBytes());
    }

    @PostMapping("/state")
    public Object load(@RequestBody byte[] body) throws Exception {
        ObjectInputStream in = new ObjectInputStream(new ByteArrayInputStream(body));
        return in.readObject();
    }
}
'''
S["0007_add_region.sql"] = '''\
ALTER TABLE orders ADD COLUMN region VARCHAR(8) NOT NULL;
UPDATE orders SET region = 'eu' WHERE country IN ('DE', 'FR');
DROP TABLE legacy_orders;
INSERT INTO archive SELECT * FROM legacy_orders;
CREATE INDEX idx_orders_region ON orders (region);
'''
S["profile.html"] = '''\
{% extends "base.html" %}
{% block body %}
<section>
  <h1>{{ user.name }}</h1>
  <p>{{ user.bio|safe }}</p>
  <a href="{{ user.site }}">site</a>
</section>
{% endblock %}
'''
S["pages.py"] = '''\
from decimal import Decimal


def page(items, number, size):
    """Items of page `number`, starting at 1."""
    start = number * size
    return items[start:start + size]


def refund(amount):
    if amount < 0:
        raise ValueError("amount")
    return Decimal(amount)


async def pay_out(account, amount):
    account.total -= amount
    await account.save()
    return account


def wait_until_ready(job, timeout_ms):
    job.wait(timeout_ms)
    return job.result


def average(values):
    return sum(values) / len(values)
'''


class Case:
    """One claim. `needle`: text of the line the problem is on (the true line). `said`: how far off the reported line is.
    `quote`: None = the true line as written, otherwise what the model wrote."""

    def __init__(self, kind, file, needle, title, message, quote=None, said=0, span=0, true_span=0, ok=True, sev="high"):
        self.kind, self.file, self.title, self.message, self.ok = kind, file, title, message, ok
        self.lines = S[file].rstrip("\n").split("\n")
        hits = [i for i, x in enumerate(self.lines, 1) if needle in x]
        assert hits, (file, needle)
        self.line = hits[0]
        self.last = self.line + max(span, true_span)
        q = self.lines[self.line - 1].strip() if quote is None else quote
        self.raw = RawFinding(quote=q, line=self.line + said, end_line=self.line + said + span, severity=sev, title=title, message=message)


C = Case
GOOD = [
    # ---- access control
    C("IDOR", "api.py", "db.get(Invoice", "Missing ownership check in get_invoice", "The endpoint returns any invoice by id without checking that it belongs to the current user. This exposes other customers' invoices."),
    C("IDOR", "api.py", "db.get(Invoice", "Potential IDOR", "Any logged in user can read any invoice. Compare `invoice.owner_id` with `user.id` before returning it."),
    C("IDOR", "server.ts", "prisma.user.findUnique", "Insecure Direct Object Reference", "The route returns any user by id without authorization, leaking data of other users."),
    C("missing authorisation", "api.py", "async def delete_order", "Missing authentication on delete_order", "Anyone can delete any order because the endpoint does not use `current_user`.", span=1),
    C("missing authorisation", "api.py", "async def delete_order", "No authorization check", "The endpoint has no permission check. Add `Depends(require_admin)` or a `PermissionError` when the caller is not the owner."),
    C("missing authorisation", "AccountController.java", "accounts.deleteById", "Missing authorization annotation", "The method deletes any account and has no `@PreAuthorize` annotation, so every caller can use it."),
    C("missing authorisation", "AccountController.java", "public void remove", "Missing authorization check", "Any caller can delete an account. Protect it with `PreAuthorize` or check the owner."),
    C("tenant filter missing", "api.py", "Order.select()", "Missing tenant filter", "The query selects orders by status only, so orders of all tenants are returned. This leaks data between tenants."),
    C("tenant filter missing", "api.py", "Order.select()", "Query not scoped to the current user", "`list_orders` ignores `user.tenant_id`, so a customer sees the orders of every customer."),
    C("mass assignment", "server.ts", "data: req.body", "Mass assignment", "The request body is written to the user without a whitelist, so a client can set `role` or `isAdmin`."),
    C("mass assignment", "shop.py", "setattr(user", "Mass assignment vulnerability", "Every key of the request is set on the user, including `is_admin`."),
    # ---- races, transactions, async
    C("race/TOCTOU", "shop.py", 'if row["stock"] >= qty', "Race condition in reserve", "Two requests can both read the same stock and oversell. Use `SELECT ... FOR UPDATE` or a conditional update."),
    C("race/TOCTOU", "shop.py", 'if row["stock"] >= qty', "Check-then-act race", "The stock is read and written in separate statements. Use `with_for_update` to lock the row."),
    C("race/TOCTOU", "server.ts", 'order.status === "open"', "Race condition / double charge", "Two parallel calls can both see `open` and charge twice. Use `prisma.$transaction` or an `idempotencyKey`."),
    C("race/TOCTOU", "store.go", "hits[r.URL.Path]++", "Concurrent map write", "HTTP handlers run in parallel and the map is not protected by a `sync.Mutex`, which panics."),
    C("missing await", "api.py", "    db.commit()", "Missing await on db.commit()", "`db.commit()` is a coroutine that is never awaited, so the deletion is not saved."),
    C("missing await", "server.ts", 'sendMail(req.body', "Unawaited promise", "`sendMail` returns a promise that is not awaited; errors are not handled and become an unhandled rejection."),
    C("missing transaction", "shop.py", "SET total = total - ?", "Non-atomic transfer", "The debit is committed before the credit. If the second statement fails the money is lost. Use a transaction.", span=2),
    C("missing transaction", "store.go", "tx.Commit()", "Missing rollback", "If `tx.Exec` fails the transaction is not rolled back and the connection leaks. Use `defer tx.Rollback()`."),
    C("missing idempotency", "api.py", "order.paid_total +=", "Webhook is not idempotent", "The provider retries webhooks, and each retry adds the amount again. Store the `event_id` and skip duplicates."),
    C("missing idempotency", "server.ts", "stripe.charges.create", "Missing idempotency key", "A retry after a timeout charges the customer twice."),
    # ---- crypto, secrets, sessions
    C("timing compare", "api.py", "if digest != signature", "Timing attack on signature comparison", "The signature is compared with `!=`. Use `hmac.compare_digest` for a constant-time comparison."),
    C("timing compare", "api.py", "if digest != signature", "Non-constant-time comparison of secret", "Comparing the webhook secret digest with != leaks timing information."),
    C("token without expiry", "api.py", "jwt.encode", "JWT without expiration", "The token has no `exp` claim, so a stolen token is valid forever."),
    C("secret in logs", "api.py", "log.info(\"login", "Password logged in plain text", "The password of the user is written to the log."),
    C("session fixation", "shop.py", 'session["uid"]', "Session fixation", "The session is not regenerated after login. Call `session.clear()` or `session.regenerate()` first."),
    # ---- injection
    C("XSS", "Panel.tsx", "dangerouslySetInnerHTML", "XSS via dangerouslySetInnerHTML", "`note.body` is rendered as HTML without sanitizing. Use `DOMPurify.sanitize`."),
    C("XSS", "Panel.tsx", "href={url}", "Potential XSS through javascript: URL", "`url` can be a `javascript:` link."),
    C("XSS", "profile.html", "user.bio|safe", "Stored XSS", "The `safe` filter turns off escaping, so a bio with a script tag runs in the browser of every visitor."),
    C("XSS", "shop.py", "<h1>Welcome", "Reflected XSS", "The name parameter is put into the page without escaping. Use `markupsafe.escape`."),
    C("XSS", "server.ts", 'res.send("<p>', "Reflected Cross-Site Scripting", "The query parameter `q` is sent back without escaping."),
    C("SSRF", "api.py", "client.get(target)", "SSRF", "The server fetches a URL chosen by the user, so internal services such as `169.254.169.254` can be reached."),
    C("SSRF", "api.py", "client.get(target)", "Server-Side Request Forgery (SSRF)", "The target URL is not validated against an allowlist. Check the host with `ipaddress` before the request."),
    C("open redirect", "shop.py", 'redirect(request.args["next"])', "Open redirect", "The next parameter is not validated. Use `url_has_allowed_host_and_scheme`."),
    C("SSTI", "shop.py", 'render_template_string("Hi', "Server-side template injection", "User input becomes part of the template, which allows remote code execution."),
    C("SSTI", "shop.py", 'render_template_string("Hi', "SSTI in hello()", "The name is concatenated into the template. Pass it as a variable to `render_template` instead."),
    C("path traversal", "server.ts", "res.sendFile", "Path traversal", "`req.query.name` may contain ../ and reach any file."),
    C("zip slip", "shop.py", "os.path.join(dest, member)", "Zip Slip", "A member name such as ../../etc/cron.d/x is written outside `dest`. Check with `os.path.realpath`."),
    C("deserialization", "api.py", "pickle.loads", "Insecure deserialization", "`pickle.loads` on the request body allows arbitrary code execution."),
    C("deserialization", "AccountController.java", "new ObjectInputStream", "Unsafe Java deserialization", "Reading an object from the request body can lead to remote code execution."),
    C("XXE", "shop.py", "resolve_entities=True", "XXE", "External entities are enabled for untrusted XML. Use `defusedxml` or `resolve_entities=False`."),
    C("XXE", "shop.py", "resolve_entities=True", "XML External Entity injection", "An attacker can read local files and the content is exposed through the parsed feed."),
    C("prototype pollution", "server.ts", "target[key] = merge", "Prototype pollution", "Keys such as `__proto__` are copied into the target.", span=0),
    C("prototype pollution", "server.ts", "for (const key in source)", "Prototype Pollution in merge()", "The keys `__proto__` and `constructor` are not rejected, which can lead to remote code execution."),
    C("SQL injection", "store.go", "fmt.Sprintf", "SQL injection", "The name is formatted into the SQL text."),
    C("SQL injection", "shop.py", "ORDER BY {sort}", "SQL injection in ORDER BY", "`sort` is inserted into the query without validation."),
    C("SQL injection", "shop.py", "conn.execute(sql)", "SQL Injection", "The query text is built from the user-supplied sort value."),
    C("command injection", "server.ts", "execSync(`convert", "Command injection", "The file name is put into a shell command."),
    C("command injection", "AccountController.java", "new ProcessBuilder", "Command injection", "The host parameter reaches sh -c."),
    C("command injection", "store.go", "exec.Command", "OS command injection", "The host parameter is concatenated into a shell command."),
    C("regex DoS", "shop.py", "re.match", "ReDoS", "The nested quantifier leads to catastrophic backtracking on long input."),
    # ---- resources, errors
    C("listener/timer leak", "Panel.tsx", "setInterval", "Interval is never cleared", "The effect has no cleanup, so every mount leaves a timer behind. Return `clearInterval`."),
    C("listener/timer leak", "Panel.tsx", "addEventListener", "Event listener leak", "The listener is not removed on unmount. Call `removeEventListener` in the cleanup."),
    C("connection leak", "store.go", 'db.Query("SELECT name', "Rows not closed", "`rows.Close` is never called, so the connection leaks."),
    C("connection leak", "shop.py", "sqlite3.connect(db)", "Connection leak", "The connection is never closed. Use `contextlib.closing`."),
    C("ignored error", "store.go", 'db.Query("SELECT name', "Ignored error", "The error returned by db.Query is discarded. If it fails, rows is nil and rows.Next() panics."),
    C("ignored error", "store.go", "tx.Commit()", "Commit error not handled", "The function does not handle the error returned by tx.Commit, so a failed commit is reported as success."),
    C("ignored error", "shop.py", "except sqlite3.Error", "Swallowed exception", "The exception is ignored without handling the error, so `conn` is undefined after three failures.", true_span=1),
    C("data exposure", "server.ts", "err.stack", "Stack trace exposed to client", "The error handler exposes internal details in the response."),
    # ---- data, numbers, time
    C("N+1", "shop.py", "SELECT name FROM customers", "N+1 query", "One query per order. Fetch all customers with a JOIN."),
    C("N+1", "shop.py", "for o in orders", "N+1 queries in order_names", "The loop runs a query for each order; use `selectinload` or one IN query."),
    C("float money", "shop.py", "float(price) * qty", "Float used for money", "Binary floating point causes rounding errors for prices. Use `Decimal`."),
    C("wrong unit", "server.ts", "cents * 100", "Wrong unit: amount multiplied twice", "`cents` is already in cents, so the customer pays 100 times the price."),
    C("wrong unit", "pages.py", "job.wait(timeout_ms)", "Milliseconds passed as seconds", "`job.wait` expects seconds, like `threading.Event.wait`, but gets milliseconds."),
    C("timezone", "shop.py", "datetime.now()", "Naive datetime comparison", "`expires_at` is stored in UTC but compared with local time. Use `datetime.now(timezone.utc)` or `utcnow`."),
    C("off by one", "pages.py", "start = number * size", "Off-by-one in pagination", "Pages start at 1, so the first page is skipped. It should be (number - 1) * size."),
    C("missing validation", "pages.py", "account.total -= amount", "Missing negative amount check", "The function does not check for a negative amount, so a payout can increase the total."),
    C("division by zero", "pages.py", "sum(values) / len(values)", "Division by zero", "`average` raises `ZeroDivisionError` for an empty list."),
    C("cache key without tenant", "shop.py", 'key = f"dash', "Cache key misses the tenant", "Users with the same id in two tenants share an entry, so data of one tenant is exposed to another."),
    C("migration", "0007_add_region.sql", "NOT NULL", "NOT NULL column without default", "The statement fails on a table that already has rows. Add a `DEFAULT` or fill the column first."),
    C("migration", "0007_add_region.sql", "DROP TABLE", "Wrong order: table dropped before copy", "legacy_orders is dropped before its rows are copied to the archive."),
    # ---- the same findings with the quoting habits of small models
    C("quote: two lines", "shop.py", 'if row["stock"] >= qty', "Race condition in reserve", "Two requests can both pass the check.", quote='if row["stock"] >= qty:\n        db.execute("UPDATE items SET stock = stock - ? WHERE sku = ?", (qty, sku))', span=1),
    C("quote: two lines", "server.ts", "const user = await prisma.user.update", "Mass assignment", "The whole request body is stored.", quote="const user = await prisma.user.update({\n    where: { id: req.params.id },\n    data: req.body,\n  });", span=3),
    C("quote: cut with ...", "shop.py", "SELECT name FROM customers", "N+1 query", "One query per order.", quote='c = db.execute("SELECT name FROM customers WHERE id = ?", ...'),
    C("quote: cut with ...", "server.ts", "stripe.charges.create", "Double charge on retry", "There is no protection against a second call.", quote="await stripe.charges.create({ ... })"),
    C("quote: spacing", "shop.py", "float(price) * qty", "Float used for money", "Rounding errors in prices.", quote="return round(float(price)*qty*(1+tax), 2)"),
    C("quote: spacing", "store.go", "hits[r.URL.Path]++", "Data race on map", "The map is written by parallel requests.", quote="hits[ r.URL.Path ]++"),
    C("quote: other quotes", "shop.py", 'session["uid"]', "Session fixation", "The session id stays the same after login.", quote="session['uid'] = user.id"),
    C("quote: with number", "shop.py", "datetime.now()", "Naive datetime", "Local time is compared with UTC.", quote="76: return token.expires_at < datetime.now()"),
    C("quote: in backticks", "pages.py", "start = number * size", "Off-by-one error", "The first page is skipped.", quote="`start = number * size`"),
    C("quote: joined lines", "api.py", "order = await db.get(Order, order_id)", "Missing authorization", "Any order can be deleted.", quote="order = await db.get(Order, order_id) await db.delete(order)", span=1),
    C("quote: signature + body", "shop.py", "def is_expired", "Wrong timezone", "Local time is compared with UTC.", quote="def is_expired(token): return token.expires_at < datetime.now()", span=1),
    C("no quote, blank line", "shop.py", "def dashboard", "Cache key without tenant", "Entries of two tenants collide.", quote="", said=-1),
    C("line off by 6", "shop.py", "float(price) * qty", "Float used for money", "Rounding errors in prices.", said=6),
    C("no quote, line off by 4", "shop.py", "float(price) * qty", "Float used for money", "`line_total` uses float for a price.", quote="", said=4),
]
W = lambda *a, **k: Case(*a, ok=False, **k)  # noqa: E731
BAD = [
    W("safe query", "shop.py", "SELECT stock FROM items", "SQL injection", "The sku is inserted into the query."),
    W("safe query", "shop.py", "SELECT name FROM customers", "SQL Injection in order_names", "The customer id is concatenated into the SQL statement."),
    W("safe query", "store.go", "tx.Exec(", "SQL injection", "Values are concatenated into the SQL query."),
    W("no query", "pages.py", "return items[start", "SQL injection", "User input is used in the query without parameters."),
    W("no secret", "pages.py", "return Decimal(amount)", "Hardcoded credentials", "The function contains a hardcoded API key."),
    W("no secret", "pages.py", "job.wait(timeout_ms)", "Sensitive data exposure", "The function exposes sensitive information."),
    W("no hash", "shop.py", "float(price) * qty", "Weak hashing", "MD5 is used."),
    W("no shell", "pages.py", "return items[start", "Command injection", "The value reaches a shell command."),
    W("no eval", "pages.py", "return Decimal(amount)", "Code injection", "The input is passed to eval, which allows arbitrary code execution."),
    W("no eval", "shop.py", "float(price) * qty", "Remote code execution", "The price is evaluated and can run arbitrary code."),
    W("no html", "pages.py", "return items[start", "XSS", "The items are not escaped."),
    W("no file", "pages.py", "return Decimal(amount)", "Path traversal", "The value can contain ../ sequences."),
    W("no pickle", "shop.py", "float(price) * qty", "Unsafe deserialization", "Untrusted data is deserialized and allows remote code execution."),
    W("invented name", "pages.py", "return Decimal(amount)", "Unused variable", "`total_refund` is assigned but never used."),
    W("invented name", "pages.py", "job.wait(timeout_ms)", "Undefined retry counter", "`retry_count` is incremented without a limit."),
    W("invented name", "shop.py", "float(price) * qty", "Wrong discount", "`discount_rate` is applied after `apply_tax()`, so the total is too high."),
    W("invented name", "store.go", "return db.Query(q)", "Global state", "The function changes `globalConn` without a lock."),
    W("invented name", "server.ts", "res.json({ ok: true })", "Unchecked quota", "`checkQuota` returns false but the result is ignored."),
    W("invented quote", "pages.py", "return Decimal(amount)", "Password in query", "The password is part of the SQL text.", quote="cursor.execute(\"SELECT * FROM users WHERE pw = '\" + pw + \"'\")"),
    W("invented quote", "shop.py", "float(price) * qty", "Missing null check", "price can be None.", quote="if price is None: return 0"),
    W("invented quote", "server.ts", "res.json({ ok: true })", "Hardcoded token", "The token is hardcoded.", quote='const token = "abc123secret";'),
    W("handled", "pages.py", "if amount < 0", "Negative amount", "The function does not handle a negative amount."),
    W("no list", "pages.py", "return Decimal(amount)", "Empty list handling", "The function does not handle the case where the list is empty."),
    W("general advice", "shop.py", "etree.fromstring", "Missing error handling", "The function does not handle exceptions that may occur during parsing."),
    W("general advice", "pages.py", "return items[start", "No error handling", "There is no handling of errors in this function."),
    W("general advice", "server.ts", "res.json({ ok: true })", "Lack of error handling", "The handler does not catch exceptions that may occur."),
    W("general advice", "store.go", "return db.Query(q)", "Error not handled", "The function does not handle errors that may occur during the query."),
    W("no division", "pages.py", "return Decimal(amount)", "Division by zero", "The function can divide by zero."),
]


S["a.php"] = '''<?php
function find($db, $name) {
  return $db->query("SELECT * FROM users WHERE name = '$name'");
}
function show($c) {
  echo "<b>" . $c . "</b>";
}
function start($user) {
  $_SESSION['id'] = $user->id;
}
'''
S["b.rb"] = '''class PostsController < ApplicationController
  def index
    @posts = Post.where("title LIKE '%#{params[:q]}%'")
  end

  def update
    post = Post.find(params[:id])
    post.update(params[:post].permit!)
  end

  def go
    redirect_to params[:url]
  end
end
'''
S["c.py"] = '''import asyncio
import subprocess
import requests
import yaml
from .auth import login_required

async def notify(users):
    for u in users:
        requests.post(u.hook, json={"id": u.id})

def read_conf(path):
    return yaml.load(open(path), Loader=yaml.Loader)

def tail(name):
    return subprocess.check_output(f"tail -n 5 /var/log/{name}", shell=True)

def last(items, n):
    return items[-n - 1:]

def charge_all(gateway, users):
    for u in users:
        try:
            gateway.charge(u)
        except Exception:
            continue

def total(prices):
    result = 0
    for p in prices:
        result += p
    return result
'''
S["d.go"] = '''package d

func Load(db *sql.DB, id int) (*User, error) {
	row := db.QueryRow(fmt.Sprintf("SELECT * FROM users WHERE id = %d OR ref = %s", id, ref))
	var u User
	row.Scan(&u.ID)
	return &u, nil
}

func Poll(url string) {
	for {
		resp, _ := http.Get(url)
		process(resp.Body)
	}
}
'''
FRESH = [
    C("sql", "a.php", "$db->query", "SQL Injection", "The $name variable is directly interpolated in the SQL query."),
    C("xss", "a.php", "echo", "XSS vulnerability", "`$c` is echoed without `htmlspecialchars`."),
    C("fixation", "a.php", "$_SESSION", "Session ID not regenerated", "Call `session_regenerate_id(true)` after login to prevent session fixation."),
    C("sql", "b.rb", "Post.where", "SQL injection in index", "User input is interpolated into the where clause."),
    C("mass", "b.rb", "permit!", "Unrestricted strong parameters", "`permit!` allows all attributes such as `user_id` and `published`."),
    C("idor", "b.rb", "Post.find(params", "No access control on update", "Any user can edit any post; scope with `current_user.posts.find`."),
    C("redirect", "b.rb", "redirect_to", "Unvalidated redirect", "Attackers can send users to a phishing site and steal credentials."),
    C("blocking", "c.py", "requests.post", "Blocking call in async function", "`requests.post` blocks the event loop. Use `httpx.AsyncClient` or `aiohttp`."),
    C("deser", "c.py", "yaml.load", "Unsafe YAML loading", "yaml.load with the full Loader can execute arbitrary code. Use `yaml.safe_load`."),
    C("leak", "c.py", "yaml.load", "File handle leak", "The file is never closed. Use a `with` statement."),
    C("command", "c.py", "check_output", "Shell injection via name", "The name reaches the shell. Use `shlex.quote`."),
    C("offbyone", "c.py", "items[-n - 1:]", "Returns one item too many", "`last` returns n + 1 items; the slice should be `items[-n:]`."),
    C("swallow", "c.py", "except Exception", "Errors silently ignored", "Failed charges are skipped without logging or handling the error."),
    C("sql", "d.go", "Sprintf", "SQL injection risk", "User input is formatted into the query with fmt.Sprintf."),
    C("ignored", "d.go", "row.Scan", "Unchecked Scan error", "The error of `row.Scan` is not checked, so `sql.ErrNoRows` returns an empty user."),
    C("ignored", "d.go", "http.Get", "Nil pointer dereference", "The error is ignored; when the request fails `resp` is nil and the program panics."),
    C("leak", "d.go", "http.Get", "Response body leak", "`resp.Body.Close()` is never called, exhausting file descriptors."),
    C("float", "c.py", "result += p", "Floating point accumulation for prices", "Summing floats loses cents; accumulate `Decimal` values."),
    W("invented", "c.py", "result += p", "Tax applied twice", "`tax_rate` is multiplied into the sum twice."),
    W("invented", "c.py", "result += p", "Missing lock", "The global `running_total` can be changed by another thread."),
    W("invented", "d.go", "return &u", "Wrong cache", "The user is stored in `userCache` without expiry."),
    W("invented", "a.php", "echo", "Uninitialized variable", "`$title` and `footer_text` are not defined."),
    W("no secret", "c.py", "result += p", "Hardcoded secret", "A key is stored in the source."),
    W("no sql", "c.py", "result += p", "SQL injection", "The prices are put into the query."),
    W("generic", "d.go", "return &u", "Missing error handling", "The function does not handle errors properly."),
    W("generic", "c.py", "yaml.load", "No exception handling", "The function does not handle exceptions when the file is missing or invalid."),
    W("no shell", "a.php", "echo", "Command injection", "The value is passed to a shell."),
    W("no pickle", "c.py", "result += p", "Insecure deserialization", "The prices are unpickled."),
    W("quote", "d.go", "return &u", "Missing check", "The id is not checked.", quote="if id < 0 { return nil }"),
    W("quote", "c.py", "return result", "Division by zero", "len can be 0.", quote="return result / len(prices)"),
]
