"""Builds evals/dataset/*.json: small files with planted bugs, plus clean files.

Each bug is located by a unique code fragment ("match"), so line numbers never drift.
Run: python evals/make_dataset.py
"""
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from evals.cases_v2 import CASES_V2  # noqa: E402

OUT = Path(__file__).parent / "dataset"

CASES = [
    {
        "id": "orders", "filename": "orders.py",
        "code": '''import sqlite3

API_KEY = "sk-live-9f2a71c0"


def average_order(totals):
    return sum(totals) / len(totals)


def find_order(db, order_id):
    query = f"SELECT * FROM orders WHERE id = {order_id}"
    return db.execute(query).fetchone()


def top_customers(orders, n=3):
    """Return the n customers who spent the most."""
    totals = {}
    for o in orders:
        totals[o["customer"]] = totals.get(o["customer"], 0) + o["total"]
    ranked = sorted(totals.items(), key=lambda kv: kv[1])
    return [name for name, _ in ranked[:n]]
''',
        "bugs": [
            {"match": 'API_KEY = "sk-live', "category": "security"},
            {"match": "return sum(totals) / len(totals)", "category": "bug"},
            {"match": 'query = f"SELECT', "category": "security"},
            {"match": "ranked = sorted(", "category": "bug"},
        ],
    },
    {
        "id": "auth_js", "filename": "auth.js",
        "code": '''const jwt = require("jsonwebtoken");
const SECRET = "dev-secret-123";

function login(req, res, users) {
  const user = users.find(u => u.email == req.body.email);
  if (user.password === req.body.password) {
    const token = jwt.sign({ id: user.id, role: user.role }, SECRET);
    res.json({ token });
  }
  res.status(401).json({ error: "invalid login" });
}

function isAdmin(token) {
  const data = jwt.decode(token);
  return data.role === "admin";
}

module.exports = { login, isAdmin };
''',
        "bugs": [
            {"match": 'const SECRET = "dev-secret', "category": "security"},
            {"match": "if (user.password === req.body.password)", "category": "bug"},
            {"match": "const data = jwt.decode(token)", "category": "security"},
            {"match": 'res.status(401).json', "category": "bug"},
        ],
    },
    {
        "id": "files", "filename": "files.py",
        "code": '''import os
import pickle
import subprocess

BASE = "/srv/uploads"


def read_upload(name):
    with open(os.path.join(BASE, name)) as f:
        return f.read()


def load_session(raw_bytes):
    return pickle.loads(raw_bytes)


def compress(filename):
    subprocess.run(f"gzip {filename}", shell=True, check=True)
''',
        "bugs": [
            {"match": "open(os.path.join(BASE, name))", "category": "security"},
            {"match": "pickle.loads(raw_bytes)", "category": "security"},
            {"match": 'subprocess.run(f"gzip', "category": "security"},
        ],
    },
    {
        "id": "pagination", "filename": "pagination.py",
        "code": '''def paginate(items, page, size=10):
    """Return page `page` (1-based) of `items`."""
    if page < 0:
        raise ValueError("page must be >= 1")
    start = page * size
    return items[start:start + size]


def total_pages(count, size=10):
    return count // size
''',
        "bugs": [
            {"match": "if page < 0:", "category": "bug"},
            {"match": "start = page * size", "category": "bug"},
            {"match": "return count // size", "category": "bug"},
        ],
    },
    {
        "id": "dedupe", "filename": "dedupe.py",
        "code": '''def unique_emails(users):
    seen = []
    result = []
    for u in users:
        email = u["email"].lower()
        if email not in seen:
            seen.append(email)
            result.append(u)
    return result


def word_counts(path, words):
    counts = {}
    for w in words:
        text = open(path).read()
        counts[w] = text.count(w)
    return counts
''',
        "bugs": [
            {"match": "if email not in seen:", "category": "performance"},
            {"match": "text = open(path).read()", "category": "performance"},
        ],
    },
    {
        "id": "cart", "filename": "cart.py",
        "code": '''def add_item(item, cart=[]):
    cart.append(item)
    return cart


def cart_total(cart):
    total = 0
    for i in range(1, len(cart)):
        total += cart[i]["price"] * cart[i]["qty"]
    return total


def load_price(lookup, sku):
    try:
        return lookup[sku]
    except:
        return 0
''',
        "bugs": [
            {"match": "def add_item(item, cart=[]):", "category": "bug"},
            {"match": "for i in range(1, len(cart)):", "category": "bug"},
            {"match": "    except:", "category": "bug"},
        ],
    },
    {
        "id": "users", "filename": "users.py",
        "code": '''import hashlib


def hash_password(password):
    return hashlib.md5(password.encode()).hexdigest()


def is_admin(user):
    return user["role"] is "admin"


def find_user(users, email):
    for u in users:
        if u["email"] == email:
            return u
''',
        "bugs": [
            {"match": "hashlib.md5(password", "category": "security"},
            {"match": 'user["role"] is "admin"', "category": "bug"},
        ],
    },
    {
        "id": "inventory", "filename": "inventory.py",
        "code": '''def stock_report(db, skus):
    report = {}
    for sku in skus:
        row = db.execute("SELECT qty FROM stock WHERE sku = '%s'" % sku).fetchone()
        report[sku] = row[0]
    return report
''',
        "bugs": [
            {"match": "db.execute(\"SELECT qty FROM stock WHERE sku = '%s'\" % sku)", "category": "security"},
            {"match": "report[sku] = row[0]", "category": "bug"},
        ],
    },
    {
        "id": "clean_math", "filename": "math_utils.py",
        "code": '''def clamp(value, low, high):
    """Limit value to the range [low, high]."""
    if low > high:
        raise ValueError("low must be <= high")
    return max(low, min(value, high))


def mean(values):
    """Average of values; 0.0 for an empty list."""
    if not values:
        return 0.0
    return sum(values) / len(values)
''',
        "bugs": [],
    },
    {
        "id": "clean_slug", "filename": "slug.py",
        "code": '''import re
import unicodedata


def slugify(text: str, max_len: int = 60) -> str:
    """Turn a title into a URL-safe slug."""
    text = unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode()
    text = re.sub(r"[^a-zA-Z0-9]+", "-", text).strip("-").lower()
    return text[:max_len].rstrip("-")
''',
        "bugs": [],
    },
    {
        "id": "clean_config_js", "filename": "config.js",
        "code": '''function requireEnv(name) {
  const value = process.env[name];
  if (!value) {
    throw new Error(`Missing environment variable ${name}`);
  }
  return value;
}

module.exports = {
  port: Number(process.env.PORT || 3000),
  databaseUrl: requireEnv("DATABASE_URL"),
};
''',
        "bugs": [],
    },
]


# A realistic service with 10 issues of different kinds, plus two "traps": correct code that weak
# reviewers wrongly flag (a parameterized query called SQL injection, a loop of numbers called sensitive data).
# Bugs here use ranges ("until") and keywords: a comment counts only if it is in the range AND talks about
# that issue, so one vague comment cannot match several bugs.
CASES.append({
    "id": "bank_service", "filename": "bank_service.py",
    "code": (Path(__file__).parent / "bank_service.py").read_text(),
    "bugs": [
        {"match": "hashlib.md5(password", "category": "security", "keywords": ["md5", "hash"]},
        {"match": "def withdraw(", "until": "conn.commit()", "category": "bug",
         "keywords": ["balance", "insufficient", "overdraw", "sufficient", "negative balance"]},
        {"match": "def transfer(", "until": "return True", "category": "bug",
         "keywords": ["negative", "positive", "validat", "amount"]},
        {"match": "def transfer(", "until": "return True", "category": "bug",
         "keywords": ["atomic", "transaction", "rollback", "partial", "inconsistent"]},
        {"match": "def register(", "until": "return True", "category": "bug",
         "keywords": ["duplicate", "unique", "already exist"]},
        {"match": "def get_connection(", "until": "build_report", "category": "bug",
         "keywords": ["close", "leak", "never closed", "unclosed"]},
        {"match": "return sum(balances) / len(balances)", "category": "bug", "keywords": ["zero", "empty", "divi"]},
        {"match": "report += str(i)", "category": "performance",
         "keywords": ["concat", "string", "join", "+=", "quadratic", "slow", "inefficient"]},
        {"match": "import os", "until": "import json", "category": "style", "keywords": ["unused", "import"]},
        {"match": "import os", "until": "build_report", "category": "style", "keywords": ["type hint", "annotation"]},
    ],
    "traps": [
        {"match": "(amount, receiver),", "keywords": ["sql", "inject"], "why": "parameterized query"},
        {"match": "def build_report(", "until": "return report", "keywords": ["sensitive", "secret", "leak", "expos", "pii"],
         "why": "the report only contains numbers"},
    ],
})


def _locate(lines, item, case_id):
    hits = [i + 1 for i, l in enumerate(lines) if item["match"] in l]
    assert hits, f"{case_id}: '{item['match']}' not found"
    if "until" not in item:
        assert len(hits) == 1, f"{case_id}: '{item['match']}' matched {hits}"
    item["line"] = hits[0]
    end = hits[0]
    if "until" in item:
        end = next(i + 1 for i in range(hits[0] - 1, len(lines)) if item["until"] in lines[i])
    item["end_line"] = end


V1_TAGS = {"orders": ["sql", "secrets"], "auth_js": ["auth"], "files": ["security"], "pagination": ["logic"],
           "dedupe": ["performance"], "cart": ["logic"], "users": ["auth"], "inventory": ["sql"],
           "clean_math": ["clean"], "clean_slug": ["clean"], "clean_config_js": ["clean"],
           "bank_service": ["financial", "sql", "leak", "trap"]}


def all_cases() -> list[dict]:
    """v1 cases (all "dev": rules were developed against them) + v2 cases with their own split."""
    out = []
    for case in CASES:
        out.append({**case, "split": "dev", "suite": "v1", "tags": V1_TAGS.get(case["id"], [])})
    out.extend({**c, "suite": c.get("suite", "v2")} for c in CASES_V2)
    ids = [c["id"] for c in out]
    assert len(ids) == len(set(ids)), "duplicate case ids"
    codes = [c["code"] for c in out]
    assert len(codes) == len(set(codes)), "duplicate case code"
    for c in out:
        assert c.get("split") in ("dev", "heldout"), f"{c['id']}: split must be dev or heldout"
    return out


def main():
    OUT.mkdir(parents=True, exist_ok=True)
    cases = all_cases()
    keep = set()
    for case in cases:
        case = json.loads(json.dumps(case))  # never mutate the source lists
        lines = case["code"].split("\n")
        for item in case["bugs"] + case.get("traps", []):
            _locate(lines, item, case["id"])
        (OUT / f"{case['id']}.json").write_text(json.dumps(case, indent=2) + "\n")
        keep.add(f"{case['id']}.json")
    for old in OUT.glob("*.json"):
        if old.name not in keep:
            old.unlink()
    held = [c for c in cases if c["split"] == "heldout"]
    large = sum(c["suite"] == "realistic" for c in cases)
    print(f"wrote {len(cases)} cases ({len(cases) - len(held)} dev, {len(held)} held-out, {large} of them realistic), "
          f"{sum(len(c['bugs']) for c in cases)} labelled problems, "
          f"{sum(len(c.get('traps', [])) for c in cases)} traps -> {OUT}")


if __name__ == "__main__":
    main()
