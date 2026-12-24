"""Known vulnerabilities of the packages a project declares, and signs of a bad package.

The list of packages is read from lock files and manifests on this machine. What is known about them comes from https://osv.dev (free, no key), and that is the one
part that needs the network: names and versions of the packages are sent there, no code. So it runs only when it was asked for (`--cve`,
`security: {cve: true}` or OSV_LOOKUP=on), or without any network from a folder with OSV records (`OSV_DB=folder`: the unpacked all.zip of an
ecosystem). Answers are kept for a day.

Only exact versions can be checked. A range such as `requests>=2` is listed as not checked instead of being guessed.

Without the network: names that are one letter away from a popular package, packages from a web address, a second package index, and install
scripts that download something."""
from __future__ import annotations

import json
import math
import os
import re
import time
import tomllib
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from core.models import Finding

AGENT = "Security: dependencies"
API = "https://api.osv.dev/v1"
DAY = 86400
MANIFEST = re.compile(r"(^|/)([^/]*requirements[^/]*\.(txt|in|lock)|requirements/[^/]+\.txt|poetry\.lock|uv\.lock|Pipfile\.lock|package-lock\.json|npm-shrinkwrap\.json|yarn\.lock|package\.json|"
                      r"go\.mod|pom\.xml|Cargo\.lock|Gemfile\.lock|composer\.lock)$")


@dataclass(frozen=True)
class Package:
    name: str
    version: str                                   # "" when the manifest does not name one exact version
    ecosystem: str                                 # as OSV writes it: PyPI, npm, Go, Maven, crates.io, RubyGems, Packagist
    path: str
    line: int = 1
    direct: bool = True

    @property
    def key(self) -> str:
        return f"{self.ecosystem}|{self.name.lower()}|{self.version}"


@dataclass
class Vulnerability:
    id: str
    summary: str = ""
    aliases: list[str] = field(default_factory=list)
    severity: str = "medium"
    score: float | None = None
    fixed: list[str] = field(default_factory=list)
    cwes: list[str] = field(default_factory=list)

    @property
    def cve(self) -> str:
        return next((x for x in [self.id, *self.aliases] if x.startswith("CVE-")), self.id)


class LookupFailed(RuntimeError):
    """The vulnerability database did not answer."""


# ---------------- reading manifests ----------------

def _at(text: str, needle: str, start: int = 0) -> int:
    i = text.find(needle, start)
    return text.count("\n", 0, i) + 1 if i >= 0 else 1


def _requirements(path: str, text: str) -> list[Package]:
    out = []
    for n, row in enumerate(text.split("\n"), 1):
        m = re.match(r"\s*([A-Za-z0-9][\w.-]*)\s*(?:\[[^\]]*\])?\s*(.*?)\s*(?:;.*)?(?:\s#.*)?\\?$", row)
        if not m or row.lstrip().startswith(("#", "-")) or "://" in row and "@" not in row:
            continue
        exact = re.fullmatch(r"===?\s*([\w.!+-]+)", re.split(r"\s+(?:#|--hash)|;", m.group(2))[0].strip())
        out.append(Package(re.sub(r"[-_.]+", "-", m.group(1)).lower(), exact.group(1) if exact else "", "PyPI", path, n))
    return out


def packages_of(path: str, text: str) -> list[Package]:
    """The packages one manifest or lock file names. A file that cannot be read gives none."""
    name = path.rsplit("/", 1)[-1]
    out: list[Package] = []
    try:
        if re.search(r"requirements", path) and name.endswith((".txt", ".in", ".lock")):
            return _requirements(path, text)
        if name in ("poetry.lock", "uv.lock", "Cargo.lock"):
            eco = "crates.io" if name == "Cargo.lock" else "PyPI"
            for p in tomllib.loads(text).get("package", []):
                if p.get("source", {}).get("virtual") if isinstance(p.get("source"), dict) else False:
                    continue
                out.append(Package(p["name"], str(p.get("version", "")), eco, path, _at(text, f'name = "{p["name"]}"'), False))
        elif name == "Pipfile.lock":
            for part in ("default", "develop"):
                out += [Package(k, str(v.get("version", "")).lstrip("="), "PyPI", path, _at(text, f'"{k}"'), False) for k, v in json.loads(text).get(part, {}).items()]
        elif name in ("package-lock.json", "npm-shrinkwrap.json"):
            data = json.loads(text)
            root = data.get("packages", {}).get("", {})
            direct = {**root.get("dependencies", {}), **root.get("devDependencies", {})}
            for k, v in data.get("packages", {}).items():
                if k and not v.get("link") and v.get("version"):
                    short = k.rsplit("node_modules/", 1)[-1]
                    out.append(Package(v.get("name", short), v["version"], "npm", path, _at(text, f'"{k}"'), short in direct))
            if not data.get("packages"):
                out += [Package(k, v.get("version", ""), "npm", path, _at(text, f'"{k}"')) for k, v in data.get("dependencies", {}).items()]
        elif name == "yarn.lock":
            for m in re.finditer(r'(?m)^"?(@?[^@"\n]+)@[^\n]*:\n\s+version:?\s+"?([^"\n]+)"?', text):
                out.append(Package(m.group(1), m.group(2), "npm", path, text.count("\n", 0, m.start()) + 1, False))
        elif name == "package.json":
            data = json.loads(text)
            for part in ("dependencies", "devDependencies", "optionalDependencies"):
                for k, v in (data.get(part) or {}).items():
                    out.append(Package(k, v if re.fullmatch(r"\d+\.\d+\.\d+[\w.-]*", str(v)) else "", "npm", path, _at(text, f'"{k}"', max(0, text.find(f'"{part}"')))))
        elif name == "go.mod":
            for m in re.finditer(r"(?m)^\s*(?:require\s+)?([\w.-]+\.[a-z]+/[^\s]+)\s+v([^\s/]+)(\s*//\s*indirect)?", text):
                out.append(Package(m.group(1), m.group(2).removesuffix("+incompatible"), "Go", path, text.count("\n", 0, m.start(1)) + 1, not m.group(3)))
        elif name == "pom.xml":
            for m in re.finditer(r"<dependency>(.*?)</dependency>", text, re.S):
                g, a, v = (re.search(rf"<{t}>\s*([^<\s]+)\s*</{t}>", m.group(1)) for t in ("groupId", "artifactId", "version"))
                if g and a:
                    version = v.group(1) if v else ""
                    if p := re.fullmatch(r"\$\{([\w.-]+)\}", version):
                        found = re.search(rf"<{re.escape(p.group(1))}>\s*([^<\s]+)\s*<", text)
                        version = found.group(1) if found else ""
                    out.append(Package(f"{g.group(1)}:{a.group(1)}", version, "Maven", path, text.count("\n", 0, m.start()) + 1))
        elif name == "Gemfile.lock":
            for m in re.finditer(r"(?m)^    ([\w.-]+) \(([\w.]+)\)", text):
                out.append(Package(m.group(1), m.group(2), "RubyGems", path, text.count("\n", 0, m.start()) + 1, False))
        elif name == "composer.lock":
            data = json.loads(text)
            out += [Package(p["name"], p["version"].lstrip("v"), "Packagist", path, _at(text, f'"{p["name"]}"'), False) for p in [*data.get("packages", []), *data.get("packages-dev", [])]]
    except (ValueError, KeyError, TypeError, AttributeError, tomllib.TOMLDecodeError):
        return out
    return out


def best_sources(manifests: dict[str, str]) -> list[Package]:
    """The packages of a project. Where a lock file has an exact version, the range of the manifest next to it is not listed again."""
    every = [p for path in sorted(manifests) for p in packages_of(path, manifests[path])]
    exact = {(p.ecosystem, p.name.lower()) for p in every if p.version}
    out: dict[str, Package] = {}
    for p in every:
        if p.version or (p.ecosystem, p.name.lower()) not in exact:
            if p.key not in out or p.direct and not out[p.key].direct:
                out[p.key] = p
    return list(out.values())


# ---------------- severity ----------------

W = {"AV": {"N": .85, "A": .62, "L": .55, "P": .2}, "AC": {"L": .77, "H": .44}, "UI": {"N": .85, "R": .62}, "C": {"H": .56, "L": .22, "N": 0}}


def cvss3(vector: str) -> float | None:
    """The base score of a CVSS 3.x vector, by the formula of the specification."""
    v = dict(x.split(":", 1) for x in vector.split("/")[1:] if ":" in x)
    try:
        changed = v["S"] == "C"
        pr = {"N": .85, "L": .68 if changed else .62, "H": .5 if changed else .27}[v["PR"]]
        iss = 1 - (1 - W["C"][v["C"]]) * (1 - W["C"][v["I"]]) * (1 - W["C"][v["A"]])
        impact = 7.52 * (iss - .029) - 3.25 * (iss - .02) ** 15 if changed else 6.42 * iss
        exploit = 8.22 * W["AV"][v["AV"]] * W["AC"][v["AC"]] * pr * W["UI"][v["UI"]]
    except KeyError:
        return None
    if impact <= 0:
        return 0.0
    raw = min((impact + exploit) * (1.08 if changed else 1), 10)
    n = round(raw * 100000)
    return n / 100000 if n % 10000 == 0 else (math.floor(n / 10000) + 1) / 10


def level(score: float) -> str:
    return "critical" if score >= 9 else "high" if score >= 7 else "medium" if score >= 4 else "low"


def read_record(d: dict, package: Package | None = None) -> Vulnerability:
    """An OSV record. Severity: the score of its CVSS 3 vector, else the word of the database it came from, else medium."""
    score = next((s for x in d.get("severity") or [] if x.get("type") == "CVSS_V3" and (s := cvss3(x.get("score", ""))) is not None), None)
    word = str((d.get("database_specific") or {}).get("severity", "")).lower()
    word = {"moderate": "medium", "important": "high"}.get(word, word)
    fixed = []
    for a in d.get("affected") or []:
        if package and (a.get("package") or {}).get("name", "").lower() != package.name.lower():
            continue
        fixed += [e["fixed"] for r in a.get("ranges") or [] if r.get("type") != "GIT" for e in r.get("events") or [] if e.get("fixed")]
    return Vulnerability(d["id"], (d.get("summary") or (d.get("details") or "").split("\n")[0])[:300], list(d.get("aliases") or []),
                         level(score) if score is not None else word if word in ("critical", "high", "medium", "low") else "medium", score, list(dict.fromkeys(fixed)),
                         list((d.get("database_specific") or {}).get("cwe_ids") or []))


# ---------------- looking up ----------------

def version_key(v: str) -> tuple:
    """Sortable form of a version for "which fix comes next": numbers by value, a pre-release before its release."""
    main, _, pre = re.sub(r"^v", "", v).partition("-")
    return tuple(int(x) if x.isdigit() else 0 for x in re.findall(r"\d+", main)[:6]), not (pre or re.search(r"(?i)\d(a|b|rc|dev|alpha|beta)\d*$", main))


def next_fix(v: Vulnerability, version: str) -> str:
    """The lowest fixed version above the installed one."""
    later = sorted((f for f in v.fixed if version_key(f) > version_key(version)), key=version_key)
    return later[0] if later else ""


def _post(url: str, body: dict) -> dict:
    import httpx
    try:
        r = httpx.post(url, json=body, timeout=30)
        r.raise_for_status()
        return r.json()
    except (httpx.HTTPError, ValueError) as e:
        raise LookupFailed(f"osv.dev did not answer: {str(e)[:200]}") from e


def _get(url: str) -> dict:
    import httpx
    try:
        r = httpx.get(url, timeout=30)
        r.raise_for_status()
        return r.json()
    except (httpx.HTTPError, ValueError) as e:
        raise LookupFailed(f"osv.dev did not answer: {str(e)[:200]}") from e


def online(packages: Sequence[Package], post: Callable[[str, dict], dict] = _post, get: Callable[[str], dict] = _get) -> dict[str, list[Vulnerability]]:
    """package key -> vulnerabilities, from osv.dev. At most 1000 packages per request; answers are cached for a day."""
    from core import cache
    out: dict[str, list[Vulnerability]] = {}
    todo: list[tuple[Package, str]] = []
    ids: dict[str, list[str]] = {}
    for p in packages:
        hit = cache._get("osv", cache.key(p.key))
        if hit and time.time() - hit["at"] < DAY:
            ids[p.key] = hit["ids"]
        else:
            ids[p.key] = []
            todo.append((p, ""))
    asked = [p for p, _ in todo]
    pages = 0
    while todo:
        pages += 1
        if pages > 50:
            raise LookupFailed("osv.dev kept sending more pages")
        some, todo = todo[:1000], todo[1000:]
        queries = [{"package": {"name": p.name, "ecosystem": p.ecosystem}, "version": p.version, **({"page_token": t} if t else {})} for p, t in some]
        results = post(f"{API}/querybatch", {"queries": queries}).get("results")
        if not isinstance(results, list) or len(results) != len(some):
            raise LookupFailed("osv.dev sent an answer that does not fit the question")
        for (p, _), r in zip(some, results, strict=True):
            ids[p.key] += [v["id"] for v in (r or {}).get("vulns") or []]
            if token := (r or {}).get("next_page_token"):
                todo.append((p, token))
    for p in asked:
        cache._put("osv", cache.key(p.key), {"at": time.time(), "ids": ids[p.key]})
    records: dict[str, dict] = {}
    for vid in sorted({v for vs in ids.values() for v in vs}):
        k = cache.key("record", vid)
        hit = cache._get("osv", k)
        if not hit or time.time() - hit["at"] > DAY:
            hit = {"at": time.time(), "record": get(f"{API}/vulns/{vid}")}
            cache._put("osv", k, hit)
        records[vid] = hit["record"]
    for p in packages:
        out[p.key] = _without_doubles([read_record(records[v], p) for v in ids[p.key] if not records[v].get("withdrawn")])
    return out


def _affects(a: dict, version: str) -> bool:
    if version in (a.get("versions") or []):
        return True
    now = version_key(version)
    for r in a.get("ranges") or []:
        if r.get("type") == "GIT":
            continue
        inside = False
        for e in sorted(r.get("events") or [], key=lambda e: version_key(next(iter(e.values())))):
            if "introduced" in e and (e["introduced"] == "0" or now >= version_key(e["introduced"])):
                inside = True
            elif "fixed" in e and now >= version_key(e["fixed"]) or "last_affected" in e and now > version_key(e["last_affected"]):
                inside = False
        if inside:
            return True
    return False


def offline(packages: Sequence[Package], folder: str) -> dict[str, list[Vulnerability]]:
    """The same from a folder with OSV records (*.json), without any network."""
    by: dict[tuple[str, str], list[dict]] = {}
    names = {(p.ecosystem, p.name.lower()) for p in packages}
    n = 0
    for path in Path(folder).rglob("*.json"):
        try:
            d = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        n += 1
        for a in d.get("affected") or []:
            k = ((a.get("package") or {}).get("ecosystem", "").split(":")[0], (a.get("package") or {}).get("name", "").lower())
            if k in names and not d.get("withdrawn") and d not in by.setdefault(k, []):
                by[k].append(d)
    if not n:
        raise LookupFailed(f"{folder} has no OSV records")
    return {p.key: _without_doubles([read_record(d, p) for d in by.get((p.ecosystem, p.name.lower()), [])
                                     if any((a.get("package") or {}).get("name", "").lower() == p.name.lower() and _affects(a, p.version) for a in d["affected"])]) for p in packages}


def _without_doubles(found: list[Vulnerability]) -> list[Vulnerability]:
    """One problem has a record in several databases (GHSA, PYSEC): kept once, the one with a score first."""
    out: list[Vulnerability] = []
    for v in sorted(found, key=lambda v: (v.score is None, not v.id.startswith("GHSA"))):
        same = next((o for o in out if {v.id, *v.aliases} & {o.id, *o.aliases}), None)
        if same is None:
            out.append(v)
        else:
            same.aliases = list(dict.fromkeys([*same.aliases, v.id, *v.aliases]))
            same.fixed = list(dict.fromkeys([*same.fixed, *v.fixed]))
    return out


def wanted(asked: bool = False) -> str:
    """"offline", "online" or "" (not asked for)."""
    if os.getenv("OSV_DB", "").strip():
        return "offline"
    return "online" if asked or os.getenv("OSV_LOOKUP", "").strip().lower() in ("on", "true", "1", "yes") else ""


# ---------------- findings ----------------

ORDER = ("critical", "high", "medium", "low")


def vulnerable(packages: Sequence[Package], known: dict[str, list[Vulnerability]]) -> list[tuple[str, Finding]]:
    """One finding per package with all its vulnerabilities, and the version that solves them."""
    out = []
    for p in packages:
        found = sorted(known.get(p.key, []), key=lambda v: ORDER.index(v.severity))
        if not found:
            continue
        fixes = [next_fix(v, p.version) for v in found]
        best = max((f for f in fixes if f), key=version_key, default="")
        rest = [v.cve for v, f in zip(found, fixes, strict=True) if not f]
        todo = (f"Update to {best} or later" if best else "There is no fixed version yet: replace the package or limit what reaches it") + (f"; not solved by it: {', '.join(rest[:5])}" if best and rest else "") + "."
        listed = "; ".join(f"{v.cve} ({v.severity}{f', CVSS {v.score}' if v.score else ''}): {v.summary or 'no summary'}" for v in found[:5])
        out.append((p.path, Finding(
            agent=AGENT, line=p.line, end_line=p.line, severity=found[0].severity, title=f"{p.name} {p.version} has {len(found)} known vulnerabilit{'ies' if len(found) > 1 else 'y'}",
            message=f"{todo} {listed}{f' and {len(found) - 5} more' if len(found) > 5 else ''}", evidence=f"osv.dev: {', '.join(v.id for v in found[:8])}", idea=f"{p.name} >= {best}" if best else "",
            status="confirmed", confidence="high", rule_id=f"osv:{found[0].id}", category="cve", cwe=next((c for v in found for c in v.cwes), "CWE-1395"),
            owasp="A06:2021 Vulnerable and Outdated Components")))
    return out


POPULAR = {
    "PyPI": """requests urllib3 numpy pandas scipy matplotlib django flask fastapi pydantic sqlalchemy pytest setuptools pip wheel six certifi idna charset-normalizer python-dateutil pyyaml boto3 botocore
        s3transfer awscli cryptography cffi pycparser packaging attrs jinja2 markupsafe click werkzeug itsdangerous pillow scikit-learn tensorflow torch transformers openai anthropic langchain httpx httpcore anyio
        starlette uvicorn gunicorn celery redis psycopg2 psycopg2-binary pymongo mysqlclient pymysql beautifulsoup4 lxml scrapy selenium paramiko colorama tqdm rich typer black ruff mypy flake8 isort virtualenv
        poetry tox coverage aiohttp tornado protobuf grpcio pyjwt passlib bcrypt python-dotenv docker kubernetes ansible jsonschema simplejson pytz tzdata networkx sympy opencv-python keras""",
    "npm": """react react-dom vue angular lodash express axios chalk commander moment dayjs typescript webpack vite rollup esbuild babel eslint prettier jest mocha chai sinon next nuxt svelte jquery bootstrap tailwindcss
        redux react-router react-router-dom mongoose sequelize knex pg mysql mysql2 sqlite3 redis ioredis socket.io ws cors helmet morgan body-parser cookie-parser dotenv nodemon pm2 jsonwebtoken bcrypt bcryptjs
        uuid nanoid rxjs graphql apollo-server passport multer sharp cheerio puppeteer playwright cross-env rimraf glob minimist yargs debug semver async bluebird request node-fetch got superagent zod joi yup
        formidable electron discord.js"""}
REAL = {"preact", "globby", "mysqldb", "aiohttp2", "types-requests", "rich-click"}       # well-known names that are close to another one
POPULAR_SETS = {k: set(v.split()) for k, v in POPULAR.items()}


def _bare(name: str) -> str:
    """Without the version some projects put into their name: psycopg2, httpx2."""
    return re.sub(r"\d+(?=-|$)", "", name)


def _near(a: str, b: str) -> bool:
    """One letter more, less, other or swapped with its neighbour."""
    if a == b or abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        diff = [i for i in range(len(a)) if a[i] != b[i]]
        return len(diff) == 1 or len(diff) == 2 and diff[1] == diff[0] + 1 and a[diff[0]] == b[diff[1]] and a[diff[1]] == b[diff[0]]
    s, t = (a, b) if len(a) < len(b) else (b, a)
    return any(t[:i] + t[i + 1:] == s for i in range(len(t)))



def typosquats(packages: Iterable[Package]) -> list[tuple[str, Finding]]:
    """Names that differ by one letter from a popular package. A hint to look, not a proof: the name may be right."""
    out = []
    for p in packages:
        popular = POPULAR_SETS.get(p.ecosystem, set())
        name = p.name.lower()
        if not p.direct or name in popular or name in REAL or len(name) < 5:
            continue
        flat = re.sub(r"[-_.]", "", name)
        close = next((x for x in sorted(popular) if len(x) >= 5 and _bare(name) != _bare(x) and (_near(name, x) or flat == re.sub(r"[-_.]", "", x))), "")
        if close:
            out.append((p.path, Finding(
                agent=AGENT, line=p.line, end_line=p.line, severity="high", title=f"`{p.name}` looks like `{close}`",
                message=f"The name is almost the name of the popular package `{close}`. Packages with such names are published to be installed by a typing mistake. Check that you mean `{p.name}`.",
                evidence="one letter or separator apart from a popular package", idea=close, status="supported", confidence="medium", rule_id="supplychain:typosquat", category="supplychain", cwe="CWE-1357",
                owasp="A08:2021 Software and Data Integrity Failures")))
    return out


def suspicious(path: str, text: str) -> list[Finding]:
    """Ways a manifest gets code from places that nobody checks."""
    out: list[Finding] = []

    def add(line: int, title: str, message: str, rule: str, severity: str = "medium", quote: str = "") -> None:
        out.append(Finding(agent=AGENT, line=line, end_line=line, severity=severity, title=title, message=message, evidence="the entry itself", status="supported", confidence="medium",
                           rule_id=f"supplychain:{rule}", category="supplychain", cwe="CWE-829", owasp="A08:2021 Software and Data Integrity Failures", quote=quote))
    lines = text.split("\n")
    name = path.rsplit("/", 1)[-1]
    if re.search(r"requirements", path) or name in ("Pipfile", "pyproject.toml", "pip.conf"):
        for n, row in enumerate(lines, 1):
            if re.match(r"\s*--extra-index-url|\s*extra-index-url\s*=", row):
                add(n, "A second package index", "pip takes the highest version of all indexes. Somebody who publishes your internal package name on PyPI with a higher version gets installed. Use --index-url with "
                    "one index that also serves the public packages.", "extra-index", "high")
            elif m := re.search(r"(?:git\+)?(https?|ssh|git)://[^\s;#]+", row) if not row.lstrip().startswith(("#", "--index-url", "-i ")) else None:
                url = m.group()
                if m.group(1) == "http":
                    add(n, "Package over an unencrypted connection", "Whoever is on the network path can replace this package.", "http", "high")
                elif url.startswith("git+") and not re.search(r"@[0-9a-f]{7,40}\b", url):
                    add(n, "Package from a git branch", "The branch can change at any time, so tomorrow's install can be other code. Name a commit.", "unpinned-git")
    if name == "package.json":
        try:
            data = json.loads(text)
        except ValueError:
            return out
        for hook in ("preinstall", "install", "postinstall", "prepare"):
            cmd = str((data.get("scripts") or {}).get(hook, ""))
            if re.search(r"(?i)curl|wget|https?://|base64|node\s+-e|eval|powershell|\bsh\s+-c", cmd):
                add(_at(text, f'"{hook}"'), f"The {hook} script runs code from outside", f"`{cmd[:150]}` runs on every machine that installs this package.", "install-script", "high")
        for part in ("dependencies", "devDependencies", "optionalDependencies"):
            for k, v in (data.get(part) or {}).items():
                if re.match(r"http://", str(v)):
                    add(_at(text, f'"{k}"'), "Package over an unencrypted connection", f"`{k}` comes from {str(v)[:100]}. Whoever is on the network path can replace it.", "http", "high")
                elif re.match(r"(git\+|https://|github:|[\w-]+/[\w.-]+$)", str(v)) and not re.search(r"#[0-9a-f]{7,40}$|#semver", str(v)):
                    add(_at(text, f'"{k}"'), "Package from a git branch or web address", f"`{k}` comes from {str(v)[:100]}, which can change at any time. Name a commit.", "unpinned-git")
    return out
